"""Concurrency hardening tests for SQLite, bounded session pool, and LLM pacing."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

from app import main as app_main
from app.agent import llm
from app.core import db


def test_sqlite_pragmas_and_journal_caching(tmp_path, monkeypatch):
    target = tmp_path / "hardened.db"
    monkeypatch.delenv("AXIOM_SQLITE_JOURNAL", raising=False)
    monkeypatch.delenv("AXIOM_SQLITE_TIMEOUT_S", raising=False)
    db.reset_schema_ready()

    with db.connect(target) as conn:
        assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        assert int(conn.execute("PRAGMA synchronous").fetchone()[0]) == 1  # NORMAL
        assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) >= 30000
        assert int(conn.execute("PRAGMA temp_store").fetchone()[0]) == 2  # MEMORY

    # Journal mode cached per resolved path
    cache_key = str(target.resolve())
    assert db._JOURNAL_SET.get(cache_key) == "WAL"

    # Switching env var re-applies journal_mode even though cached
    monkeypatch.setenv("AXIOM_SQLITE_JOURNAL", "DELETE")
    with db.connect(target) as conn:
        assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "delete"
    assert db._JOURNAL_SET.get(cache_key) == "DELETE"


def test_sqlite_20_concurrent_writers_succeed(tmp_path):
    target = tmp_path / "writers.db"
    db.reset_schema_ready()
    with db.connect(target, write=True) as conn:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY AUTOINCREMENT, worker INT, seq INT)")

    errors: list[Exception] = []

    def writer(wid: int) -> None:
        try:
            for seq in range(5):
                with db.connect(target, write=True) as conn:
                    conn.execute("INSERT INTO items (worker, seq) VALUES (?, ?)", (wid, seq))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=20) as ex:
        list(ex.map(writer, range(20)))

    assert errors == []
    with db.connect(target) as conn:
        count = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    assert count == 100


def test_start_session_uses_bounded_pool_and_dedupes(monkeypatch):
    submitted: list[str] = []
    release = threading.Event()

    class _FakePool:
        def submit(self, fn, lock, sid):
            submitted.append(sid)

            def _run():
                try:
                    release.wait(timeout=2.0)
                finally:
                    lock.release()

            t = threading.Thread(target=_run, daemon=True)
            t.start()
            return t

    monkeypatch.setattr(app_main, "_session_executor", lambda: _FakePool())
    sid = "sess-pool-test-1"
    try:
        assert app_main._start_session(sid) is True
        # Second concurrent start for same sid must be rejected
        assert app_main._start_session(sid) is False
        assert submitted == [sid]
    finally:
        release.set()
        time.sleep(0.05)


def test_llm_pacing_reserves_slots_and_decays(monkeypatch):
    llm.reset_pacing()
    key = "openai|http://local|muse"
    sleeps: list[float] = []
    monkeypatch.setattr(llm.time, "sleep", lambda s: sleeps.append(round(s, 3)))

    # Unthrottled: zero sleep
    llm._pace(key)
    assert sleeps == []

    # Throttle sets 12s gap; 3 concurrent callers reserve staggered slots
    llm._throttled(key)
    assert llm._PACING_GAP[key] == 12.0
    now_ref = 1000.0
    monkeypatch.setattr(llm.time, "time", lambda: now_ref)
    llm._LAST_REQUEST_AT[key] = now_ref

    llm._pace(key)
    llm._pace(key)
    llm._pace(key)
    assert sleeps == [12.0, 24.0, 36.0]

    # Successful calls halve the gap until it clears completely (< 1.0s)
    llm._unthrottled(key)
    assert llm._PACING_GAP[key] == 6.0
    llm._unthrottled(key)
    assert llm._PACING_GAP[key] == 3.0
    llm._unthrottled(key)
    assert llm._PACING_GAP[key] == 1.5
    llm._unthrottled(key)
    assert key not in llm._PACING_GAP


def test_parse_base_urls():
    assert llm.parse_base_urls("") == []
    assert llm.parse_base_urls("http://127.0.0.1:8080/v1/") == ["http://127.0.0.1:8080/v1"]
    assert llm.parse_base_urls(
        "http://127.0.0.1:8080/v1/ , http://127.0.0.1:8081/v1\nhttp://127.0.0.1:8080/v1"
    ) == ["http://127.0.0.1:8080/v1", "http://127.0.0.1:8081/v1"]


def test_acquire_endpoint_splits_20_sessions_10_10_and_sticks():
    llm.reset_endpoint_pool()
    pool_url = "http://127.0.0.1:8080/v1,http://127.0.0.1:8081/v1"

    assigned: dict[str, str] = {}
    for i in range(20):
        sid = f"top20-session-{i}"
        with llm.acquire_endpoint(pool_url, session_id=sid) as ep:
            assigned[sid] = ep

    c8080 = sum(1 for v in assigned.values() if v.endswith(":8080/v1"))
    c8081 = sum(1 for v in assigned.values() if v.endswith(":8081/v1"))
    assert c8080 == 10
    assert c8081 == 10

    # Subsequent turns for every session stay pinned to the exact same GPU endpoint
    for sid, first_ep in assigned.items():
        with llm.acquire_endpoint(pool_url, session_id=sid) as ep2:
            assert ep2 == first_ep


def test_openai_client_chat_uses_sticky_endpoint_and_meta(monkeypatch):
    from app.audit.context import audit_context

    llm.reset_endpoint_pool()
    pool_url = "http://127.0.0.1:8080/v1,http://127.0.0.1:8081/v1"

    class _FakeCfg:
        def provider(self):
            return "custom"

        def preset(self):
            return {"api": "openai", "base_url": pool_url}

        def base_url(self):
            return pool_url

        def model(self):
            return "muse-glimmer-1.5"

        def api_key(self):
            return ""

        def temperature(self):
            return 0.2

        def max_tokens(self):
            return 256

        def llm_request_timeout_s(self):
            return 30.0

    seen: list[tuple[str, str]] = []

    class _FakeResp:
        status_code = 200
        text = ""

        def json(self):
            return {"choices": [{"message": {"content": "ok"}}]}

    def fake_post(url, payload, headers, params=None, meta=None, timeout=None):
        seen.append((url, (meta or {}).get("base_url", "")))
        return _FakeResp()

    monkeypatch.setattr(llm, "_post", fake_post)
    client = llm.OpenAIClient(_FakeCfg())

    with audit_context(session_id="sticky-alpha"):
        client.chat([{"role": "user", "content": "turn 1"}], [])
        client.chat([{"role": "user", "content": "turn 2"}], [])
    with audit_context(session_id="sticky-beta"):
        client.chat([{"role": "user", "content": "turn 1"}], [])

    assert seen[0][0] == seen[1][0]
    assert seen[0][1] == seen[1][1]
    assert seen[2][0] != seen[0][0]
    assert seen[0][1] in ("http://127.0.0.1:8080/v1", "http://127.0.0.1:8081/v1")
    assert seen[2][1] in ("http://127.0.0.1:8080/v1", "http://127.0.0.1:8081/v1")

