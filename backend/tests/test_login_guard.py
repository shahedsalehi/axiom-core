"""Brute-force login-guard tests: threshold, windows, isolation, reset.

Covers ``app.core.login_guard.LoginGuard`` at unit level (injectable clock,
mirroring the SessionStore test style from test_auth_flow.py) and the wired
POST /api/auth/login behavior end-to-end: 429 envelope after the failure
threshold, window/lockout expiry restoring access, username/IP isolation,
success resetting counters, disabled-mode pass-through, map bounding, and
malformed-env fall-back to safe defaults.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core import accounts
from app.core.config import (
    DEFAULT_AUTH_FAILURE_WINDOW_MIN,
    DEFAULT_AUTH_LOCKOUT_MIN,
    DEFAULT_AUTH_MAX_FAILURES,
    ENV_AUTH_FAILURE_WINDOW_MIN,
    ENV_AUTH_LOCKOUT_MIN,
    ENV_AUTH_MAX_FAILURES,
    Settings,
    load_settings,
)
from app.core.login_guard import LOGIN_GUARD, LoginGuard
from app.main import app

GUARD_ENV_VARS = (
    ENV_AUTH_MAX_FAILURES,
    ENV_AUTH_FAILURE_WINDOW_MIN,
    ENV_AUTH_LOCKOUT_MIN,
)


class FakeClock:
    """Injectable clock seam; starts far above epoch so arithmetic stays sane."""

    def __init__(self, start: float = 1_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture()
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    """Enable auth + pin the guard knobs so tests are env-independent.

    (``test_disabled_mode_is_zero_behavior_passthrough`` flips it back off.)
    """
    monkeypatch.setenv("AXIOM_AUTH_ENABLED", "1")
    for name in GUARD_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    return FakeClock()


@pytest.fixture()
def guard(clock: FakeClock) -> LoginGuard:
    return LoginGuard(now=clock)


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Fresh client: temp auth stores + cleared guard singleton.

    Both stores are redirected to the same database — a login creates the user in
    one and the session in the other, so they must agree.
    """
    monkeypatch.setattr(accounts.USERS, "path", tmp_path / "users.json")
    monkeypatch.setattr(accounts.SESSIONS, "path", tmp_path / "users.json")
    accounts.SESSIONS.clear()
    LOGIN_GUARD.clear()
    yield TestClient(app)
    accounts.SESSIONS.clear()
    LOGIN_GUARD.clear()


def _enable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AXIOM_AUTH_ENABLED", "1")


# ---------------------------------------------------------------------------
# unit level: LoginGuard mechanics (injectable clock)
# ---------------------------------------------------------------------------


def test_threshold_trips_lockout(guard: LoginGuard, clock: FakeClock) -> None:
    for _ in range(DEFAULT_AUTH_MAX_FAILURES - 1):
        guard.record_failure("alice", "1.1.1.1")
        clock.advance(1)
    assert not guard.is_locked("alice", "1.1.1.1")
    guard.record_failure("alice", "1.1.1.1")  # N-th failure trips the lock
    assert guard.is_locked("alice", "1.1.1.1")


def test_window_expiry_drops_old_failures(guard: LoginGuard, clock: FakeClock) -> None:
    for _ in range(DEFAULT_AUTH_MAX_FAILURES - 1):
        guard.record_failure("alice", "1.1.1.1")
    clock.advance(DEFAULT_AUTH_FAILURE_WINDOW_MIN * 60 + 1)
    assert not guard.is_locked("alice", "1.1.1.1")
    assert len(guard) == 0  # out-of-window identities pruned outright
    # fresh slate: needs a full threshold worth of NEW failures to trip
    for _ in range(DEFAULT_AUTH_MAX_FAILURES - 1):
        guard.record_failure("alice", "1.1.1.1")
        clock.advance(1)
    assert not guard.is_locked("alice", "1.1.1.1")
    guard.record_failure("alice", "1.1.1.1")
    assert guard.is_locked("alice", "1.1.1.1")


def test_lockout_duration_honored(guard: LoginGuard, clock: FakeClock) -> None:
    for _ in range(DEFAULT_AUTH_MAX_FAILURES):
        guard.record_failure("alice", "1.1.1.1")
    assert guard.is_locked("alice", "1.1.1.1")
    clock.advance(DEFAULT_AUTH_LOCKOUT_MIN * 60 - 1)
    assert guard.is_locked("alice", "1.1.1.1")  # still inside the lockout
    clock.advance(2)
    assert not guard.is_locked("alice", "1.1.1.1")  # lockout elapsed


def test_username_and_ip_are_independent_identities(
    guard: LoginGuard, clock: FakeClock
) -> None:
    # Tripping (alice @ 1.1.1.1) locks exactly that pair's TWO keys...
    for _ in range(DEFAULT_AUTH_MAX_FAILURES):
        guard.record_failure("alice", "1.1.1.1")
        clock.advance(1)
    assert guard.is_locked("alice", "1.1.1.1")
    # ...an unrelated user from an unrelated IP is completely unaffected.
    assert not guard.is_locked("bob", "2.2.2.2")
    # Sharing ONE identity still blocks (either counter tripping is enough):
    # bob behind the burned IP and alice from a fresh IP are both rejected...
    assert guard.is_locked("bob", "1.1.1.1")
    assert guard.is_locked("alice", "2.2.2.2")
    # ...and each key carries independent state (no cross-namespace aliasing).
    for _ in range(DEFAULT_AUTH_MAX_FAILURES):
        guard.record_failure("carol", "3.3.3.3")
    assert set(guard._locked_until) == {
        "user:alice",
        "ip:1.1.1.1",
        "user:carol",
        "ip:3.3.3.3",
    }


def test_success_reset_clears_counters(guard: LoginGuard, clock: FakeClock) -> None:
    for _ in range(DEFAULT_AUTH_MAX_FAILURES - 1):
        guard.record_failure("alice", "1.1.1.1")
    guard.reset("alice", "1.1.1.1")
    assert len(guard) == 0
    assert not guard.is_locked("alice", "1.1.1.1")
    # a full fresh threshold is required again
    for _ in range(DEFAULT_AUTH_MAX_FAILURES - 1):
        guard.record_failure("alice", "1.1.1.1")
        clock.advance(1)
    assert not guard.is_locked("alice", "1.1.1.1")


def test_disabled_mode_is_zero_behavior_passthrough(
    guard: LoginGuard, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AXIOM_AUTH_ENABLED", "0")  # explicit opt-out; ON is the default
    for i in range(25):
        guard.record_failure(f"user{i}", f"10.0.0.{i % 3}")
    assert not guard.is_locked("user0", "10.0.0.0")
    assert len(guard) == 0  # nothing was ever counted


def test_pruning_keeps_map_bounded(guard: LoginGuard, clock: FakeClock) -> None:
    monkey_free = clock  # readability alias
    for i in range(60):
        monkey_free.advance(DEFAULT_AUTH_FAILURE_WINDOW_MIN * 60 + 60)
        guard.record_failure(f"u{i}", f"10.0.0.{i}")
        # every stale identity aged fully out of the window before each step
        assert len(guard) <= 2
    assert len(guard) <= 2


def test_concurrent_failures_stay_consistent(
    guard: LoginGuard, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AXIOM_AUTH_ENABLED", "1")

    def hammer() -> None:
        for _ in range(25):
            guard.record_failure("alice", "1.1.1.1")

    threads = [threading.Thread(target=hammer) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    total = 8 * 25
    assert len(guard._fails["user:alice"]) == total
    assert len(guard._fails["ip:1.1.1.1"]) == total
    assert guard._locked_until["user:alice"] > 0


# ---------------------------------------------------------------------------
# settings plumbing: malformed env falls back safely
# ---------------------------------------------------------------------------


def test_guard_settings_defaults_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in GUARD_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    st = load_settings()
    assert st.auth_max_failures == DEFAULT_AUTH_MAX_FAILURES
    assert st.auth_failure_window_min == DEFAULT_AUTH_FAILURE_WINDOW_MIN
    assert st.auth_lockout_min == DEFAULT_AUTH_LOCKOUT_MIN


@pytest.mark.parametrize(
    ("env_name", "attr", "default"),
    [
        (ENV_AUTH_MAX_FAILURES, "auth_max_failures", DEFAULT_AUTH_MAX_FAILURES),
        (
            ENV_AUTH_FAILURE_WINDOW_MIN,
            "auth_failure_window_min",
            DEFAULT_AUTH_FAILURE_WINDOW_MIN,
        ),
        (ENV_AUTH_LOCKOUT_MIN, "auth_lockout_min", DEFAULT_AUTH_LOCKOUT_MIN),
    ],
)
def test_malformed_env_values_fall_back_to_default(
    monkeypatch: pytest.MonkeyPatch, env_name: str, attr: str, default: int
) -> None:
    for bad in ("abc", "", "  ", "0", "-3"):
        monkeypatch.setenv(env_name, bad)
        assert getattr(load_settings(), attr) == default, f"{env_name}={bad!r}"


@pytest.mark.parametrize(
    "env_name",
    GUARD_ENV_VARS,
)
def test_validate_warns_on_malformed_and_non_positive(
    monkeypatch: pytest.MonkeyPatch, env_name: str
) -> None:
    monkeypatch.setenv(env_name, "not-a-number")
    diags = Settings.load().validate()
    warn = [d for d in diags if d[0] == "warn" and d[1] == env_name]
    assert len(warn) == 1 and "non-integer" in warn[0][2]

    monkeypatch.setenv(env_name, "-2")
    diags = Settings.load().validate()
    warn = [d for d in diags if d[0] == "warn" and d[1] == env_name]
    assert len(warn) == 1 and "non-positive" in warn[0][2]


def test_validate_clean_when_guard_vars_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in GUARD_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    s = Settings(api_token="tok", host="127.0.0.1")
    assert [d for d in s.validate() if d[1] in GUARD_ENV_VARS] == []


# ---------------------------------------------------------------------------
# API level: POST /api/auth/login wiring
# ---------------------------------------------------------------------------


def test_api_too_many_attempts_returns_429_envelope(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch)
    accounts.USERS.create("alice", "s3cret")
    for _ in range(DEFAULT_AUTH_MAX_FAILURES):  # Nth failure trips the lock
        r = client.post("/api/auth/login", json={"username": "alice", "password": "nope"})
        assert r.status_code == 401
    r = client.post("/api/auth/login", json={"username": "alice", "password": "nope"})
    assert r.status_code == 429
    body = r.json()
    assert body["ok"] is False
    assert body["detail"] == "too many attempts"
    assert body["request_id"]
    assert r.headers.get("x-request-id") == body["request_id"]
    assert "set-cookie" not in {k.lower() for k in r.headers.keys()}


def test_api_lockout_expires_after_lockout_window(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch)
    accounts.USERS.create("alice", "s3cret")
    for _ in range(DEFAULT_AUTH_MAX_FAILURES):
        client.post("/api/auth/login", json={"username": "alice", "password": "nope"})
    assert (
        client.post("/api/auth/login", json={"username": "alice", "password": "nope"}).status_code
        == 429
    )
    real_now = LOGIN_GUARD._now
    monkeypatch.setattr(
        LOGIN_GUARD,
        "_now",
        lambda: real_now() + (DEFAULT_AUTH_LOCKOUT_MIN * 60) + 1,
    )
    r = client.post("/api/auth/login", json={"username": "alice", "password": "nope"})
    assert r.status_code == 401  # unlocked again, back to invalid credentials


def test_api_a_correct_password_still_works_while_locked(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A username-only lockout must not let an outsider keep the real owner out.

    The guard still refuses a WRONG password with 429; the correct one is the proof of
    identity and resets the counters.
    """
    _enable(monkeypatch)
    accounts.USERS.create("alice", "s3cret")
    for _ in range(DEFAULT_AUTH_MAX_FAILURES):
        client.post("/api/auth/login", json={"username": "alice", "password": "nope"})
    assert LOGIN_GUARD.is_locked("alice", "testclient")
    ok = client.post("/api/auth/login", json={"username": "alice", "password": "s3cret"})
    assert ok.status_code == 200
    assert not LOGIN_GUARD.is_locked("alice", "testclient")


def test_api_success_resets_failure_counter(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch)
    accounts.USERS.create("alice", "s3cret")
    for _ in range(DEFAULT_AUTH_MAX_FAILURES - 1):
        client.post("/api/auth/login", json={"username": "alice", "password": "nope"})
    ok = client.post("/api/auth/login", json={"username": "alice", "password": "s3cret"})
    assert ok.status_code == 200
    r = client.post("/api/auth/login", json={"username": "alice", "password": "nope"})
    assert r.status_code == 401  # NOT 429 — the success wiped the counters
    assert len(LOGIN_GUARD._fails["user:alice"]) == 1  # counting from scratch


def test_api_wrong_usernames_do_not_touch_other_identities(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch)
    accounts.USERS.create("alice", "pw")
    accounts.USERS.create("bob", "pw")
    for _ in range(DEFAULT_AUTH_MAX_FAILURES):
        assert (
            client.post(
                "/api/auth/login", json={"username": "mallory", "password": "x"}
            ).status_code
            == 401
        )
    # mallory tripped BOTH its own username counter and the shared client-IP
    # counter on the same attempt...
    assert (
        client.post(
            "/api/auth/login", json={"username": "mallory", "password": "x"}
        ).status_code
        == 429
    )
    # ...and exactly those two identities are locked; never-attempted
    # usernames carry zero state. (Everyone behind the locked IP sees 429 —
    # intended conservative IP behavior.)
    assert set(LOGIN_GUARD._locked_until) == {"user:mallory", "ip:testclient"}
    assert "user:alice" not in LOGIN_GUARD._fails
    assert "user:bob" not in LOGIN_GUARD._fails


def test_api_disabled_mode_never_locks(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AXIOM_AUTH_ENABLED", "0")  # explicit opt-out; ON is the default
    for _ in range(DEFAULT_AUTH_MAX_FAILURES + 5):
        r = client.post("/api/auth/login", json={"username": "ghost", "password": "x"})
        assert r.status_code == 401
    assert len(LOGIN_GUARD) == 0  # guard stayed completely idle
