"""HTTP client for the Axiom CLI and the MCP server.

ONE client, two adapters. The CLI and the MCP server both talk to the running Axiom backend over
HTTP rather than dispatching tools directly, and that is a design decision rather than a
convenience:

* **No second tool dispatcher.** If either adapter called `invoke_tool` itself there would be two
  implementations of tool dispatch, and they would drift.
* **Provenance survives.** Every response carries its `EpistemicStatus` and `model_metadata`
  because the backend puts them there. An adapter that reached into the engine could forget.
* **Everything is audited.** A call made through the API is recorded in the ledger and attributed
  to a session, so a terminal question is as inspectable as a web one.

The client is deliberately dependency-light (`httpx` only) and has no `import app`, which is what
lets it be used from a machine that only has the CLI installed.
"""

from __future__ import annotations

import json
import os
from typing import Any
from urllib.parse import quote

__all__ = ["AxiomClient", "AxiomError", "VersionSkew", "token_path"]


class AxiomError(RuntimeError):
    """A call failed. Carries an HTTP status when there was one."""

    def __init__(self, message: str, *, status: int = 0, body: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.body = body


class VersionSkew(AxiomError):
    """The client and the server are from different checkouts."""


def token_path() -> "os.PathLike[str] | str":
    """Where a saved session token lives. `AXIOM_TOKEN_FILE` overrides; tests redirect it.

    Deliberately a file rather than a keyring: the backend already treats the session token as a
    bearer cookie, and a 0600 file is honest about what it is. A keyring integration would be a
    platform dependency for a minor convenience.
    """
    override = os.environ.get("AXIOM_TOKEN_FILE")
    if override:
        return override
    return os.path.join(os.path.expanduser("~"), ".axiom", "token")


def save_token(token: str) -> str:
    """Persist a session token with owner-only permissions where possible. Returns the path."""
    path = str(token_path())
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(token.strip() + "\n")
    try:  # POSIX only; on Windows the file inherits the profile's ACL.
        os.chmod(path, 0o600)
    except Exception:  # noqa: BLE001
        pass
    return path


def load_token() -> str:
    """The saved token, or "". Never raises: a missing file is normal."""
    try:
        with open(token_path(), encoding="utf-8") as fh:
            return fh.read().strip()
    except Exception:  # noqa: BLE001
        return ""


def _default_base_url() -> str:
    """Where the backend lives. `AXIOM_API_URL` wins, then localhost."""
    return (os.environ.get("AXIOM_API_URL") or "http://127.0.0.1:8000").rstrip("/")


class AxiomClient:
    """A thin, typed-ish wrapper over the Axiom REST API.

    Auth uses the same session cookie the web UI uses: `AXIOM_TOKEN` carries a session token when
    the backend has auth enabled, and is sent as the `axiom_session` cookie. No new auth mechanism
    is invented, so a token minted for the browser works here.
    """

    def __init__(
        self,
        base_url: str | None = None,
        *,
        token: str | None = None,
        timeout: float = 300.0,
    ) -> None:
        self.base_url = (base_url or _default_base_url()).rstrip("/")
        self.token = token if token is not None else (os.environ.get("AXIOM_TOKEN") or load_token())
        self.timeout = timeout

    # ------------------------------------------------------------------ transport --

    def _client(self):
        import httpx

        headers = {"Accept": "application/json"}
        if self.token:
            headers["Cookie"] = f"axiom_session={self.token}"
        return httpx.Client(
            base_url=self.base_url, timeout=self.timeout, headers=headers, follow_redirects=True
        )

    def request(
        self, method: str, path: str, *, json_body: Any = None, timeout: float | None = None
    ) -> Any:
        import httpx

        url = path if path.startswith("/") else f"/{path}"
        try:
            with self._client() as c:
                res = c.request(
                    method, url, json=json_body, timeout=timeout if timeout is not None else self.timeout
                )
        except httpx.ConnectError as exc:
            raise AxiomError(
                f"cannot reach Axiom at {self.base_url}. Is the backend running? ({exc})"
            ) from exc
        except httpx.TimeoutException as exc:
            raise AxiomError(
                f"the request to {url} timed out after "
                f"{timeout if timeout is not None else self.timeout:.0f}s"
            ) from exc

        if res.status_code == 401:
            raise AxiomError(
                "authentication required -- set AXIOM_TOKEN to a session token "
                "(the backend has AXIOM_AUTH_ENABLED on)",
                status=401,
            )
        if res.status_code >= 400:
            detail = ""
            try:
                payload = res.json()
                detail = str(payload.get("detail") or payload.get("error") or payload)
            except Exception:  # noqa: BLE001
                detail = res.text[:400]
            raise AxiomError(
                f"{method} {url} -> {res.status_code}: {detail}",
                status=res.status_code,
                body=detail,
            )
        if not res.content:
            return {}
        try:
            return res.json()
        except Exception:  # noqa: BLE001
            return {"text": res.text}

    def get(self, path: str, **kw: Any) -> Any:
        return self.request("GET", path, **kw)

    def post(self, path: str, json_body: Any = None, **kw: Any) -> Any:
        return self.request("POST", path, json_body=json_body, **kw)

    def delete(self, path: str, **kw: Any) -> Any:
        return self.request("DELETE", path, **kw)

    # ------------------------------------------------------------------ auth --

    def login(self, username: str, password: str) -> str:
        """Exchange credentials for a session token. Returns the raw token.

        The backend sets an HttpOnly cookie; httpx reads it back out of the response, so the CLI
        carries the same credential the browser does rather than a new scheme.
        """
        import httpx

        try:
            with httpx.Client(base_url=self.base_url, timeout=30.0) as c:
                res = c.post(
                    "/api/auth/login", json={"username": username, "password": password}
                )
        except httpx.ConnectError as exc:
            raise AxiomError(f"cannot reach Axiom at {self.base_url} ({exc})") from exc
        if res.status_code >= 400:
            detail = ""
            try:
                detail = str(res.json().get("detail") or "")
            except Exception:  # noqa: BLE001
                detail = res.text[:200]
            raise AxiomError(f"login failed ({res.status_code}): {detail}", status=res.status_code)
        token = ""
        for name in ("axiom_session", "session"):
            value = res.cookies.get(name)
            if value:
                token = value
                break
        if not token:
            token = str((res.json() or {}).get("token") or "")
        if not token:
            raise AxiomError(
                "login succeeded but no session token was returned; use AXIOM_TOKEN instead",
                status=res.status_code,
            )
        self.token = token
        return token

    def whoami(self) -> dict:
        return self.get("/api/auth/me")

    # ------------------------------------------------------------------ health --

    def health(self) -> dict:
        return self.get("/api/health")

    # ------------------------------------------------------------------ plugins --

    def plugins(self) -> dict:
        return self.get("/api/plugins")

    def plugin_enable(self, slug: str) -> dict:
        return self.post(f"/api/plugins/{slug}/enable", {})

    def plugin_disable(self, slug: str) -> dict:
        return self.post(f"/api/plugins/{slug}/disable", {})

    def plugin_reload(self) -> dict:
        return self.post("/api/plugins/reload", {})

    def plugin_settings(self, slug: str) -> dict:
        return self.get(f"/api/plugins/{slug}/settings")

    def plugin_save_settings(self, slug: str, values: dict) -> dict:
        return self.request("PUT", f"/api/plugins/{slug}/settings", json_body={"values": values})

    def check_version(self, *, strict: bool = False) -> dict:
        """Compare the server's commit with this checkout's, and complain if they differ.

        A CLI from one tree talking to a server from another fails confusingly -- a field that
        exists in one and not the other produces an error that looks like a bug in the command.
        `--strict` turns the warning into a refusal.
        """
        from . import __version__

        try:
            server = self.health()
        except AxiomError:
            raise
        server_sha = str(server.get("git_sha") or "")
        local_sha = _local_git_sha()
        info = {
            "client_version": __version__,
            "server_version": server.get("version") or "",
            "server_git_sha": server_sha,
            "local_git_sha": local_sha,
            "base_url": self.base_url,
            "skew": bool(server_sha and local_sha and server_sha != local_sha),
        }
        if info["skew"] and strict:
            raise VersionSkew(
                f"the server is at {server_sha} but this CLI is at {local_sha}; "
                "re-run without --strict to continue anyway"
            )
        return info

    # ------------------------------------------------------------------ agent --

    def chat(self, message: str, *, session_id: str = "", **kw: Any) -> dict:
        body = {"message": message, "session_id": session_id}
        body.update(kw)
        return self.post("/api/agent/chat", body)

    def chat_history(self, session_id: str) -> dict:
        return self.get(f"/api/agent/chat/{session_id}/history")

    def sessions(self, limit: int = 50, *, status: str = "", kind: str = "") -> list[dict]:
        q = [f"limit={int(limit)}"]
        if status:
            q.append(f"status={status}")
        if kind:
            q.append(f"kind={kind}")
        return (self.get(f"/api/agent/sessions?{'&'.join(q)}") or {}).get("sessions") or []

    def skills(self, **kw: Any) -> dict:
        """The skill library (index-backed). Pass source/tag/enabled to filter."""
        from urllib.parse import urlencode

        query = urlencode({k: v for k, v in kw.items() if v not in ("", None)})
        return self.get(f"/api/skills{'?' + query if query else ''}") or {}

    def skill(self, slug: str) -> dict:
        return self.get(f"/api/skills/{slug}") or {}

    def create_skill(self, slug: str, text: str, *, note: str = "") -> dict:
        return self.post(f"/api/skills/{slug}", {"text": text, "note": note}) or {}

    def jobs(self) -> dict:
        """Scheduled jobs plus their stats and the latest runs."""
        return self.get("/api/jobs") or {}

    def job_runs(self, job_id: str, limit: int = 20) -> dict:
        return self.get(f"/api/jobs/{job_id}/runs?limit={int(limit)}") or {}

    def session(self, session_id: str) -> dict:
        return self.get(f"/api/agent/sessions/{session_id}")

    def config(self) -> dict:
        return self.get("/api/agent/config")

    # ------------------------------------------------------------------ economy --

    def econ_state(self, *, refresh: bool = False) -> dict:
        if refresh:
            return self.post("/api/econ/state/refresh", {})
        return self.get("/api/econ/state")

    def econ_targets(self) -> dict:
        return self.get("/api/econ/targets")

    def econ_forks(self, limit: int = 20) -> list[dict]:
        return (self.get(f"/api/econ/forks?limit={int(limit)}") or {}).get("forks") or []

    def econ_reports(self, limit: int = 25) -> list[dict]:
        return (self.get(f"/api/econ/reports?limit={int(limit)}") or {}).get("reports") or []

    def econ_report(self, *, focus: str = "", deterministic_only: bool = False, **kw: Any) -> dict:
        body = {"focus": focus, "deterministic_only": deterministic_only}
        body.update(kw)
        return self.post("/api/econ/report", body)

    # ----------------------------------------------------------------- archive --
    def archive_status(self) -> dict:
        return self.get("/api/data/documents/backfill")

    def archive_backfill(
        self,
        symbols: list[str],
        *,
        start: str = "",
        end: str = "",
        chunk_days: int = 90,
        yahoo_fallback: bool = True,
    ) -> dict:
        body: dict[str, Any] = {
            "symbols": list(symbols),
            "chunk_days": int(chunk_days),
            "yahoo_fallback": bool(yahoo_fallback),
        }
        if start:
            body["start"] = start
        if end:
            body["end"] = end
        return self.post("/api/data/documents/backfill", body)

    def archive_search(self, *, as_of: str = "", symbol: str = "", limit: int = 50) -> dict:
        q = [f"limit={int(limit)}"]
        if as_of:
            q.append(f"as_of={as_of}")
        if symbol:
            q.append(f"symbol={symbol}")
        return self.get("/api/data/documents?" + "&".join(q))

    def econ_counts(self) -> dict:
        return self.get("/api/econ/counts")

    # ------------------------------------------------------------------ reports --

    def morning_brief(self, payload: dict | None = None) -> dict:
        return self.post("/api/agent/morning-brief", payload or {})

    def weekly_brief(self, payload: dict | None = None) -> dict:
        return self.post("/api/agent/weekly-brief", payload or {})

    def portfolio_review(self, payload: dict | None = None) -> dict:
        return self.post("/api/agent/portfolio-review", payload or {})

    def crypto_brief(self, payload: dict | None = None) -> dict:
        return self.post("/api/agent/crypto-brief", payload or {})

    def desk_run(self, payload: dict | None = None) -> dict:
        """Start the daily Desk Run (swing deliverable, plan P2-4)."""
        return self.post("/api/agent/desk-run", payload or {})

    # -------------------------------------------------------------- the desk --

    def today(self, *, fx: float = 1.0) -> dict:
        """Mode, NAV, allocation, position flags and the pace (plan P3-5)."""
        return self.get(f"/api/today?fx_cad_usd={float(fx or 1.0)}")

    def positions(self, *, status: str = "open", limit: int = 50) -> dict:
        return self.get(f"/api/portfolio/positions?status={quote(str(status), safe='')}&limit={int(limit)}")

    def approve(self, token: str, *, dry_run: bool = False) -> dict:
        """Redeem a signed approval link (single use)."""
        return self.post(f"/api/execution/approve/{quote(str(token), safe='')}", {"dry_run": bool(dry_run)})

    def queue(self) -> dict:
        """Order intents waiting for the 09:35 window."""
        return self.get("/api/execution/queue")

    def cancel_intent(self, intent_id: str) -> dict:
        return self.post(f"/api/execution/queue/{quote(str(intent_id), safe='')}/cancel", {})

    def stance(self) -> dict:
        """The current allocation stance (Q2-7)."""
        return self.get("/api/portfolio/stance")

    def scoreboard(self) -> dict:
        """Household / active sleeve versus the benchmark (Q5-1)."""
        return self.get("/api/portfolio/scoreboard")

    def weekly_review(self) -> dict:
        """The deterministic weekly review: sections plus rendered markdown (Q4-3)."""
        return self.get("/api/portfolio/weekly-review")

    def readiness(self) -> dict:
        """Trading-readiness checks for the desk (Q5-5)."""
        return self.get("/api/portfolio/readiness")

    # ------------------------------------------------------------------ tools --

    def tools(self) -> list[dict]:
        """The tool registry as the model sees it, for `axiom tools`."""
        return (self.get("/api/agent/tools") or {}).get("tools") or []


def _local_git_sha() -> str:
    """This checkout's commit, or "" when unknown. Never raises."""
    try:
        from app.audit.provenance import git_sha

        return git_sha()
    except Exception:  # noqa: BLE001
        pass
    try:
        import subprocess

        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return out.stdout.strip()
    except Exception:  # noqa: BLE001
        return ""


def dumps(value: Any) -> str:
    """Stable JSON for `--json` output: sorted keys, native types, no NaN."""
    from .render import json_safe

    return json.dumps(json_safe(value), indent=2, sort_keys=True, ensure_ascii=False)
