"""Research memo store (feature #5) — empty-store grace, save/list roundtrip,
status transitions + validation, research-health stale/incomplete detection,
and never-raising on missing files. No live network; store root is injected."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest


def _fresh_store(tmp_path, sub="memos"):
    from app.memo import MemoStore

    return MemoStore(root=tmp_path / sub)


# ---------- empty store (graceful) ----------


def test_list_memos_empty(tmp_path):
    from app.memo import list_memos

    out = list_memos(root=tmp_path / "memos")
    assert out == {"memos": []}


def test_research_health_empty(tmp_path):
    from app.memo import research_health

    h = research_health(root=tmp_path / "memos")
    assert h["total"] == 0
    assert h["by_status"] == {}
    assert h["stale"] == []
    assert h["pending"] == []
    assert h["note"]


def test_get_memo_missing_returns_none(tmp_path):
    from app.memo import get_memo

    assert get_memo("does-not-exist", root=tmp_path / "memos") is None


def test_never_raises_on_missing_root(tmp_path):
    """A root that does not exist (or cannot be read) must never raise."""
    from app.memo import get_memo, list_memos, research_health, save_memo, update_memo_status

    missing = tmp_path / "nope" / "still-nope"
    assert list_memos(root=missing) == {"memos": []}
    assert get_memo("x", root=missing) is None
    assert research_health(root=missing)["total"] == 0
    saved = save_memo({"symbol": "SPY", "thesis": "t"}, root=missing)
    assert saved["symbol"] == "SPY"
    assert update_memo_status("nope", "active", root=missing) is None


# ---------- save + list roundtrip ----------


def test_save_and_list_roundtrip(tmp_path):
    from app.memo import get_memo, list_memos, save_memo

    saved = save_memo(
        {
            "symbol": "spy",
            "thesis": "Regime rotation favors long SPY.",
            "evidence_trail": [{"source": "backtest", "claim": "sharpe 1.2"}],
            "catalysts": "Fed cut",
            "risks": "Inflation spike",
            "sizing": "2% risk",
            "status": "research",
            "plan_id": "plan123456",
        },
        root=tmp_path / "memos",
    )
    assert saved["symbol"] == "SPY"  # normalized upper
    assert saved["status"] == "research"
    assert saved["created_at"] == saved["updated_at"]
    assert saved["plan_id"] == "plan123456"

    got = get_memo(saved["id"], root=tmp_path / "memos")
    assert got == saved

    listed = list_memos(root=tmp_path / "memos")["memos"]
    assert len(listed) == 1
    assert listed[0]["id"] == saved["id"]
    assert listed[0]["thesis"] == "Regime rotation favors long SPY."


def test_save_is_idempotent_by_id(tmp_path):
    from app.memo import list_memos, save_memo

    first = save_memo({"id": "memo001", "symbol": "AAPL", "thesis": "v1"}, root=tmp_path / "memos")
    second = save_memo({"id": "memo001", "symbol": "AAPL", "thesis": "v2", "risks": "r"}, root=tmp_path / "memos")
    assert second["id"] == "memo001"
    assert second["thesis"] == "v2"
    assert second["created_at"] == first["created_at"]  # created_at preserved on update
    assert len(list_memos(root=tmp_path / "memos")["memos"]) == 1


def test_save_without_id_creates_fresh_ids(tmp_path):
    from app.memo import save_memo

    a = save_memo({"symbol": "A"}, root=tmp_path / "memos")
    b = save_memo({"symbol": "B"}, root=tmp_path / "memos")
    assert a["id"] and b["id"]
    assert a["id"] != b["id"]


def test_save_defaults_status_watch_and_lists_newest_first(tmp_path):
    from app.memo import list_memos, save_memo

    save_memo({"id": "m1", "thesis": "old"}, root=tmp_path / "memos")
    save_memo({"id": "m2", "thesis": "new"}, root=tmp_path / "memos")
    listed = list_memos(root=tmp_path / "memos")["memos"]
    assert [m["id"] for m in listed] == ["m2", "m1"]  # newest first
    assert all(m["status"] == "watch" for m in listed)


# ---------- status transitions ----------


def test_update_status_roundtrip(tmp_path):
    from app.memo import get_memo, save_memo, update_memo_status

    memo = save_memo({"id": "m1", "symbol": "NVDA"}, root=tmp_path / "memos")
    updated = update_memo_status("m1", "active", root=tmp_path / "memos")
    assert updated["status"] == "active"
    assert updated["updated_at"] >= memo["updated_at"]
    assert get_memo("m1", root=tmp_path / "memos")["status"] == "active"


def test_update_status_invalid_rejected(tmp_path):
    from app.memo import save_memo, update_memo_status

    save_memo({"id": "m1", "symbol": "NVDA"}, root=tmp_path / "memos")
    with pytest.raises(ValueError):
        update_memo_status("m1", "hyperactive", root=tmp_path / "memos")
    # status unchanged after rejection
    assert update_memo_status("m1", "watch", root=tmp_path / "memos")["status"] == "watch"


def test_update_status_missing_memo_returns_none(tmp_path):
    from app.memo import update_memo_status

    assert update_memo_status("ghost", "active", root=tmp_path / "memos") is None


# ---------- research health: stale + incomplete ----------


def _seed_memo(root, memo_id, **fields):
    """Seed a memo with an explicit updated_at, bypassing save()'s 'now' stamp.

    The store used to be one JSON file per memo; it is a SQLite table now, so this
    writes the row straight into the store's database. Same intent as before: put a
    memo in the store with a chosen timestamp so staleness is deterministic.
    """
    import json as _json

    from app.memo import VALID_STATUSES, MemoStore

    data = {
        "id": memo_id,
        "symbol": "SPY",
        "thesis": "t",
        "evidence_trail": [],
        "catalysts": "",
        "risks": "r",
        "sizing": "",
        "status": "watch",
        "notes": "",
        "plan_id": "",
        "created_at": "2026-01-01 00:00:00",
        "updated_at": "2026-01-01 00:00:00",
    }
    data.update(fields)
    if data["status"] not in VALID_STATUSES:
        data["status"] = "watch"
    body = {
        key: data[key]
        for key in ("thesis", "evidence_trail", "catalysts", "risks", "sizing", "notes")
    }
    with MemoStore(root=root)._open() as conn:
        conn.execute(
            "INSERT INTO memos (id, seq, symbol, status, plan_id, created_at, updated_at, doc) "
            "VALUES (:id, (SELECT COALESCE(MAX(seq), 0) FROM memos) + 1, :symbol, :status, "
            ":plan_id, :created_at, :updated_at, :doc)",
            {
                "id": memo_id,
                "symbol": data["symbol"],
                "status": data["status"],
                "plan_id": data["plan_id"],
                "created_at": data["created_at"],
                "updated_at": data["updated_at"],
                "doc": _json.dumps(body),
            },
        )


def test_research_health_detects_stale_and_pending(tmp_path):
    from app.memo import research_health

    root = tmp_path / "memos"
    old = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")
    fresh = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _seed_memo(root, "stale_one", symbol="AAPL", status="watch", updated_at=old)
    _seed_memo(root, "fresh_one", symbol="MSFT", status="active", updated_at=fresh)
    _seed_memo(root, "incomplete", symbol="TSLA", status="research", updated_at=fresh, thesis="", risks="")

    h = research_health(root=root)
    assert h["total"] == 3
    assert h["by_status"] == {"watch": 1, "active": 1, "research": 1}

    stale_ids = [s["id"] for s in h["stale"]]
    assert "stale_one" in stale_ids
    assert "fresh_one" not in stale_ids

    pending_ids = [p["id"] for p in h["pending"]]
    assert "incomplete" in pending_ids
    inc = next(p for p in h["pending"] if p["id"] == "incomplete")
    assert set(inc["missing"]) == {"thesis", "risks"}
    assert "stale_one" not in pending_ids  # has thesis + risks


# ---------- security: memo_id path traversal (E1) ----------


def test_save_rejects_path_traversal_ids(tmp_path):
    from app.memo import save_memo

    root = tmp_path / "memos"
    for bad in ("../evil", "..\\evil", "a/b", "a b", ".", "..", "a..b", "a.b"):
        with pytest.raises(ValueError):
            save_memo({"id": bad, "symbol": "SPY", "thesis": "t"}, root=root)
    # nothing escaped the store root: no stray json anywhere under tmp_path
    assert list(root.glob("*.json")) == []
    assert list(tmp_path.rglob("evil.json")) == []


def test_get_delete_are_safe_for_path_traversal_ids(tmp_path):
    from app.memo import MemoStore, get_memo

    root = tmp_path / "memos"
    store = MemoStore(root=root)
    for bad in ("../evil", "..\\evil", "a/b", "a b", ".", "..", "a.b"):
        assert get_memo(bad, root=root) is None
        assert store.delete(bad) is False
    assert list(root.glob("*.json")) == []
    assert list(tmp_path.rglob("evil.json")) == []


def test_empty_id_is_an_auto_new_memo_inside_root(tmp_path):
    """An empty id means 'create a fresh memo', and it must land in THIS store."""
    from app.memo import MemoStore, list_memos, save_memo

    root = tmp_path / "memos"
    saved = save_memo({"id": "", "symbol": "SPY", "thesis": "t"}, root=root)
    assert saved["id"]
    assert len(list_memos(root=root)["memos"]) == 1
    # retrievable from the store built on that root...
    assert MemoStore(root=root).get(saved["id"])["symbol"] == "SPY"
    # ...and nothing was written as JSON beside it
    assert list(root.glob("*.json")) == []


def test_save_rejects_invalid_status_with_valueerror(tmp_path):
    """E18 — save() must behave like update_status(): bad statuses raise."""
    from app.memo import save_memo

    with pytest.raises(ValueError):
        save_memo({"id": "m1", "status": "hyperactive"}, root=tmp_path / "memos")


def test_auto_ids_are_full_uuid4_hex(tmp_path):
    """E20 — new ids are 32-char uuid4 hex (idempotency-safe, no retry dups)."""
    from app.memo import save_memo

    root = tmp_path / "memos"
    a = save_memo({"symbol": "A"}, root=root)
    b = save_memo({"symbol": "B"}, root=root)
    assert len(a["id"]) == 32 and set(a["id"]).issubset("0123456789abcdef")
    assert a["id"] != b["id"]


# ---------- corrupt stored data degrades gracefully (E2) ----------
# These replace the old file-quarantine tests. The store is SQLite now, so a memo
# cannot arrive as unparsable JSON — but its `doc` blob can still be damaged, and
# that must degrade rather than break the memo's own read or the whole list.


def test_corrupt_doc_blob_degrades_instead_of_breaking_get(tmp_path):
    from app.memo import MemoStore, get_memo, list_memos

    root = tmp_path / "memos"
    store = MemoStore(root=root)
    _seed_memo(root, "m1", symbol="SPY")
    with store._open() as conn:
        conn.execute(
            "UPDATE memos SET doc = :doc WHERE id = :id", {"doc": "{not json", "id": "m1"}
        )

    memo = get_memo("m1", root=root)
    assert memo is not None
    # The row still resolves with its columns intact; the damaged body simply
    # contributes nothing. get() does not invent defaults — the old corrupt-file
    # path behaved the same way, returning whatever survived the parse.
    assert memo["id"] == "m1"
    assert memo["symbol"] == "SPY"
    assert "thesis" not in memo or memo["thesis"] == ""
    # ...whereas the projection the API actually serves is always complete.
    listed = next(m for m in list_memos(root=root)["memos"] if m["id"] == "m1")
    assert listed["thesis"] == ""
    assert listed["evidence_trail"] == []


def test_corrupt_doc_blob_does_not_break_the_list(tmp_path):
    from app.memo import MemoStore, list_memos

    root = tmp_path / "memos"
    store = MemoStore(root=root)
    _seed_memo(root, "good", symbol="S")
    _seed_memo(root, "bad", symbol="B")
    with store._open() as conn:
        conn.execute("UPDATE memos SET doc = :doc WHERE id = :id", {"doc": "<<<", "id": "bad"})

    out = list_memos(root=root)["memos"]
    assert sorted(m["id"] for m in out) == ["bad", "good"]
    assert next(m for m in out if m["id"] == "bad")["thesis"] == ""


def test_persistence_failure_reported_as_persisted_false(tmp_path, monkeypatch):
    """A failed revision insert rolls back the edited memo."""
    import sqlite3

    from app import memo

    store = memo.MemoStore(root=tmp_path / "memos")
    original = store.save({"id": "m1", "symbol": "SPY", "thesis": "before"})

    def fail_revision(*args, **kwargs):
        raise sqlite3.OperationalError("revision insert failed")

    monkeypatch.setattr(memo, "_record_revision", fail_revision)
    saved = store.save({"id": "m1", "thesis": "after"})
    assert saved.get("persisted") is False
    assert saved["id"] == "m1"
    assert store.get("m1") == original
    assert [row["thesis"] for row in store.revisions("SPY", scope="")] == ["before"]


def test_memo_revision_history_is_scoped_and_skips_identical_saves(tmp_path):
    from app.memo import MemoNotFound, MemoStore

    store = MemoStore(root=tmp_path / "memos")
    data = {"id": "m1", "symbol": "SPY", "thesis": "first", "catalysts": "filing"}
    created = store.save({**data, "owner_user": "bob"}, owner="alice")
    assert created["owner_user"] == "alice"
    store.save(data, owner="alice")
    store.save({"id": "m1", "thesis": "revised", "catalysts": ""}, owner="alice")
    store.update_status("m1", "active", owner="alice")
    with pytest.raises(MemoNotFound):
        store.save({"id": "m1", "thesis": "unauthorized"}, owner="bob")
    with pytest.raises(MemoNotFound):
        store.update_status("m1", "dropped", owner="bob")
    assert store.revisions("SPY", scope="bob") == []
    assert [(row["revision"], row["thesis"], row["catalysts"], row["status"])
            for row in store.revisions("SPY", scope="alice")] == [
        (3, "revised", "", "active"), (2, "revised", "", "watch"), (1, "first", "filing", "watch"),
    ]
    assert store.delete("m1")
    assert not store.revisions("SPY", scope="alice")


def test_memo_migration_marks_legacy_content_as_baseline(tmp_path, monkeypatch):
    from app.core import db
    from app.memo import MemoStore

    path = tmp_path / "existing.db"
    with monkeypatch.context() as m:
        m.setattr(db, "CURRENT_SCHEMA_VERSION", 46)
        with db.connect(path) as conn:
            db.init_schema(conn)
            conn.execute(
                "INSERT INTO memos (id, seq, symbol, status, created_at, updated_at, owner_user, doc) "
                "VALUES ('legacy', 1, 'spy', 'watch', '2026-11-20', '2026-11-27', 'alice', :doc)",
                {"doc": '{"thesis":"Imported thesis","catalysts":"Old filing"}'},
            )
    store = MemoStore(db_path=path)
    store.save({"id": "legacy", "thesis": "Next thesis"}, owner="alice")
    revised, original = store.revisions("SPY", scope="alice")
    assert revised["revision"] == 2 and not revised["baseline"]
    assert original["revision"] == 1 and original["baseline"]
    assert original["saved_at"] == "2026-11-27" and original["thesis"] == "Imported thesis"


def test_concurrent_memo_edits_preserve_both_fields_and_revisions(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from app.memo import MemoStore

    path = tmp_path / "memo.db"
    first, second = MemoStore(db_path=path), MemoStore(db_path=path)
    first.save({"id": "m1", "symbol": "SPY", "thesis": "initial"}, owner="alice")
    second.get("m1")
    ready = Barrier(2, timeout=5)

    def change(store, fields):
        ready.wait()
        return store.save({"id": "m1", **fields}, owner="alice")

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(change, first, {"thesis": "revised"})
        b = pool.submit(change, second, {"catalysts": "filing"})
        assert all(item.result().get("persisted") is not False for item in (a, b))
    revisions = first.revisions("SPY", scope="alice")
    assert [item["revision"] for item in revisions] == [3, 2, 1]
    assert revisions[0]["thesis"] == "revised" and revisions[0]["catalysts"] == "filing"


# ---------- payload extras survive re-saves (E9) ----------


def test_save_preserves_extra_payload_fields(tmp_path):
    from app.memo import get_memo, save_memo

    root = tmp_path / "memos"
    first = save_memo(
        {"id": "m1", "symbol": "SPY", "thesis": "v1", "tags": ["macro"], "priority": "high", "custom": {"x": 1}},
        root=root,
    )
    assert first["tags"] == ["macro"]
    second = save_memo({"id": "m1", "symbol": "SPY", "thesis": "v2"}, root=root)
    assert second["tags"] == ["macro"]
    assert second["priority"] == "high"
    assert second["custom"] == {"x": 1}
    assert get_memo("m1", root=root)["tags"] == ["macro"]


# ---------- list sorts the FULL scanned set, then truncates (E10) ----------


def test_list_sorts_full_set_before_truncating(tmp_path):
    from app.memo import MemoStore

    root = tmp_path / "memos"
    store = MemoStore(root=root)
    # The old version made the OLD memo's *file* newer (mtime) to prove the sort used
    # the recorded timestamp rather than the filesystem. The equivalent claim now is
    # that it sorts on the stored created_at rather than on insertion order: "new" is
    # seeded FIRST (so it has the LOWER seq), and only created_at can put it first.
    _seed_memo(
        root, "new", symbol="S", created_at="2026-03-01 00:00:00", updated_at="2026-03-01 00:00:00"
    )
    _seed_memo(
        root, "old", symbol="S", created_at="2026-01-01 00:00:00", updated_at="2026-01-01 00:00:00"
    )
    assert [m["id"] for m in store.list(limit=1)] == ["new"]
