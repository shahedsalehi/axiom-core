"""`PlanStore` on SQLite: shape, ordering, legacy import and concurrency.

The store used to be one JSON file per plan, listed by globbing the directory
and sorting on each file's mtime. These tests pin what the migration must not
change (the 12-key list row that feeds ``/api/plans``, most-recently-written
first), what it must now guarantee (a concurrent ``update()`` cannot be lost)
and how the one-time JSON import behaves (non-recursive, ledger-tracked,
corrupt files skipped).
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from app.agent.plan import PlanStore
from app.agent.store import SessionStore
from app.core import db

# The exact list row ``/api/plans`` returns. ``owner_user`` joined deliberately
# (P1-4): the Plans page badges a plan as mine / shared / heritage, which needs the
# memory-partition bucket. It is not a learning's provenance ``owner``.
LIST_ROW_KEYS = {
    "id",
    "date",
    "ts",
    "kind",
    "title",
    "symbol",
    "n_ideas",
    "report_preview",
    "session_id",
    "owner_user",
    "run_started_at",
    "run_finished_at",
    "latest_evaluation",
}


# --------------------------------------------------------------- the shape ---


def test_plan_list_row_key_set_is_pinned(tmp_path) -> None:
    """The plan list row IS the HTTP contract.

    The JSON store returned exactly these 12 keys and the Plans page reads them
    directly (``p.title``, ``p.n_ideas``, ``p.report_preview``,
    ``p.latest_evaluation?.date``, …), so the SQLite projection must match
    key-for-key: a silent shape change here breaks the page without failing any
    behaviour test.
    """
    store = PlanStore(root=tmp_path / "plans")
    plan = store.create(
        title="Morning Brief",
        report="# Head line\nsecond line",
        trade_plan=[{"symbol": "SPY"}, {"symbol": "QQQ"}],
        symbol="SPY",
        session_id="s1",
    )
    row = next(r for r in store.list() if r["id"] == plan["id"])

    assert set(row) == LIST_ROW_KEYS
    assert row["id"] == plan["id"]
    assert row["title"] == "Morning Brief"
    assert row["symbol"] == "SPY"
    assert row["session_id"] == "s1"
    assert row["n_ideas"] == 2
    assert row["report_preview"] == "Head line"      # first line, md stripped
    assert row["latest_evaluation"] is None          # no evaluations yet
    assert row["run_started_at"] == plan["run_started_at"]
    assert row["run_finished_at"] == plan["run_finished_at"]


def test_list_projects_the_preview_and_the_latest_evaluation(tmp_path) -> None:
    """``report_preview`` = the 220-char first line of market_report/report, and
    ``latest_evaluation`` = the last evaluation's four projected keys."""
    store = PlanStore(root=tmp_path / "plans")
    plan = store.create(title="P", report="report body", market_report="# Market head", trade_plan=[])
    pid = plan["id"]

    store.add_evaluation(pid, {"date": "2026-01-02", "plan_would_have": "loss",
                               "plan_avg_return_pct": -1.5, "spy_return_pct": 0.25,
                               "ideas": [{"symbol": "SPY"}]})
    store.add_evaluation(pid, {"date": "2026-01-03", "plan_would_have": "profit",
                               "plan_avg_return_pct": 2.5, "spy_return_pct": 0.5,
                               "extra": "ignored"})
    row = next(r for r in store.list() if r["id"] == pid)

    assert row["report_preview"] == "Market head"     # market_report wins over report
    assert row["latest_evaluation"] == {
        "date": "2026-01-03",
        "plan_would_have": "profit",
        "plan_avg_return_pct": 2.5,
        "spy_return_pct": 0.5,
    }

    long_line = "x" * 400
    other = store.create(title="Long", report=long_line)
    preview = next(r for r in store.list() if r["id"] == other["id"])["report_preview"]
    assert len(preview) == 221 and preview.endswith("…")


def test_list_never_reads_the_doc_blob(tmp_path) -> None:
    """A row whose ``doc`` is not even JSON still lists: ``list()`` reads only
    the projected scalar columns, so the 30 KB report is never parsed."""
    store = PlanStore(root=tmp_path / "plans")
    store.create(title="Good", report="body")
    with db.connect(store.db_path) as conn:
        conn.execute(
            "INSERT INTO plans (id, seq, updated_at, ts, date, doc) "
            "VALUES (:id, :seq, :updated_at, :ts, :date, :doc)",
            {"id": "broken", "seq": 99, "updated_at": 5.0, "ts": 5.0,
             "date": "2026-01-01", "doc": "not json at all"},
        )

    ids = [r["id"] for r in store.list()]
    assert "broken" in ids

    # get() degrades to the column scalars instead of raising.
    doc = store.get("broken")
    assert doc is not None
    assert doc["id"] == "broken"
    assert doc["date"] == "2026-01-01"
    assert doc["title"] == ""


# ------------------------------------------------------------- the ordering ---


def test_list_is_most_recently_written_first_and_every_write_bumps_it(tmp_path) -> None:
    """``updated_at`` replaces the old file-mtime sort: creating a plan puts it
    first, and *any* write (update / evaluation / report checks) re-sorts."""
    store = PlanStore(root=tmp_path / "plans")
    first = store.create(title="First", report="a")
    time.sleep(0.01)
    second = store.create(title="Second", report="b")
    assert [r["id"] for r in store.list()] == [second["id"], first["id"]]

    with db.connect(store.db_path) as conn:
        before = conn.execute(
            "SELECT updated_at, seq FROM plans WHERE id = :id", {"id": first["id"]}
        ).fetchone()

    assert store.update(first["id"], outcomes=[{"symbol": "SPY"}]) is True
    assert [r["id"] for r in store.list()] == [first["id"], second["id"]]

    with db.connect(store.db_path) as conn:
        after = conn.execute(
            "SELECT updated_at, seq FROM plans WHERE id = :id", {"id": first["id"]}
        ).fetchone()
    assert after["updated_at"] > before["updated_at"]
    assert after["seq"] > before["seq"]          # the version token moves too

    # add_evaluation and attach_report_checks are writes as well.
    assert store.add_evaluation(second["id"], {"date": "2026-01-01"}) is True
    assert [r["id"] for r in store.list()] == [second["id"], first["id"]]
    assert store.attach_report_checks(first["id"], lint={"grounded_share": 0.5}) is True
    assert [r["id"] for r in store.list()] == [first["id"], second["id"]]


def test_list_limit_keeps_the_json_store_behaviour(tmp_path) -> None:
    store = PlanStore(root=tmp_path / "plans")
    for i in range(5):
        store.create(title=f"P{i}", report="r")
        time.sleep(0.005)
    assert len(store.list(limit=2)) == 2
    # The JSON store appended one row before checking the limit.
    assert len(store.list(limit=0)) == 1


# --------------------------------------------------------------- the writes ---


def test_update_replaces_top_level_fields_and_reports_missing(tmp_path) -> None:
    store = PlanStore(root=tmp_path / "plans")
    pid = store.create(title="P", report="old", trade_plan=[{"symbol": "SPY"}])["id"]

    assert store.update(
        pid,
        report="new",
        market_report="new market",
        trade_plan=[{"symbol": "QQQ"}, {"symbol": "IWM"}],
    ) is True
    doc = store.get(pid)
    assert doc["report"] == "new"
    assert [i["symbol"] for i in doc["trade_plan"]] == ["QQQ", "IWM"]
    # The list projection follows the fields it owns.
    row = next(r for r in store.list() if r["id"] == pid)
    assert row["n_ideas"] == 2
    assert row["report_preview"] == "new market"   # market_report wins, as before

    assert store.update("does-not-exist", report="x") is False
    assert store.get("does-not-exist") is None


def test_update_does_not_lose_a_concurrent_write(tmp_path, monkeypatch) -> None:
    """Two threads updating *different* fields of the same plan must both land.

    The JSON store read the document, changed a field and rewrote the whole file,
    so the slower writer silently clobbered the faster one. The SQLite
    ``update()`` re-applies the change to a re-read document when the version it
    read is stale — proven here by holding one writer inside its read window
    while the other commits.
    """
    import app.agent.plan as plan_mod

    store = PlanStore(root=tmp_path / "plans")
    pid = store.create(title="Race", report="r")["id"]
    assert store.update(pid, alpha=0, beta=0) is True

    real_row_to_doc = plan_mod._row_to_doc
    first_read = threading.Event()
    writer_b_done = threading.Event()
    state = {"first": True}
    guard = threading.Lock()

    def slow_row_to_doc(row):
        doc = real_row_to_doc(row)
        if threading.current_thread().name == "writer-a":
            with guard:
                first = state["first"]
                state["first"] = False
            if first:
                # A is now holding a copy of the document that does not yet
                # contain B's field: exactly the lost-update window.
                first_read.set()
                assert writer_b_done.wait(10)
        return doc

    monkeypatch.setattr(plan_mod, "_row_to_doc", slow_row_to_doc)

    errors: list[str] = []

    def writer_a() -> None:
        try:
            store.update(pid, alpha=1)
        except Exception as exc:  # noqa: BLE001 - asserted below
            errors.append(f"a: {type(exc).__name__}: {exc}")

    def writer_b() -> None:
        try:
            assert first_read.wait(10)
            store.update(pid, beta=2)
        except Exception as exc:  # noqa: BLE001 - asserted below
            errors.append(f"b: {type(exc).__name__}: {exc}")
        finally:
            writer_b_done.set()

    threads = [
        threading.Thread(target=writer_a, name="writer-a"),
        threading.Thread(target=writer_b, name="writer-b"),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)
    monkeypatch.undo()

    assert errors == []
    doc = store.get(pid)
    assert doc["alpha"] == 1, "the stale writer overwrote the concurrent field"
    assert doc["beta"] == 2


def test_update_survives_parallel_writers_on_different_fields(tmp_path) -> None:
    """Same guarantee under real (unsynchronised) parallel writers: every
    round's field values survive the other thread's rounds."""
    store = PlanStore(root=tmp_path / "plans")
    pid = store.create(title="Parallel", report="r")["id"]
    rounds = 25
    errors: list[str] = []

    def worker(field: str) -> None:
        for i in range(rounds):
            try:
                assert store.update(pid, **{field: i}) is True
            except Exception as exc:  # noqa: BLE001 - asserted below
                errors.append(f"{field}: {type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker, args=(f,)) for f in ("alpha", "beta")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert errors == []
    doc = store.get(pid)
    # Both writers' streams survived: each field ends at its last write.
    assert doc["alpha"] == rounds - 1
    assert doc["beta"] == rounds - 1


def test_delete_only_removes_that_row(tmp_path) -> None:
    store = PlanStore(root=tmp_path / "plans")
    keep = store.create(title="Keep", report="r")["id"]
    drop = store.create(title="Drop", report="r")["id"]

    assert store.delete(drop) is True
    assert store.delete(drop) is False          # already gone
    assert [r["id"] for r in store.list()] == [keep]


# ---------------------------------------------------------- legacy import ---


def _write_legacy(path: Path, doc: dict, mtime: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    os.utime(path, (mtime, mtime))


def _legacy_fixture(root: Path) -> None:
    """Two real plans (same date, different mtimes), a corrupt file, a non-JSON
    file, and a junk *subdirectory* the import must never descend into."""
    root.mkdir(parents=True, exist_ok=True)
    _write_legacy(root / "older.json", {
        "id": "older", "ts": 100.0, "date": "2026-10-09", "kind": "weekly",
        "title": "Older", "report": "# Older report", "market_report": "# Older market",
        "trade_plan": [{"symbol": "SPY"}], "symbol": "SPY", "session_id": "sess-1",
        "evaluations": [{"date": "2026-10-10", "plan_would_have": "profit",
                         "plan_avg_return_pct": 1.25, "spy_return_pct": 0.5}],
    }, mtime=1_700_000_000.0)
    _write_legacy(root / "newer.json", {
        "id": "newer", "ts": 200.0, "date": "2026-10-09", "kind": "weekly",
        "title": "Newer", "report": "# Newer report", "market_report": "# Newer market",
        "trade_plan": [{"symbol": "QQQ"}, {"symbol": "IWM"}], "symbol": "QQQ",
        "evaluations": [],
    }, mtime=1_700_000_500.0)
    (root / "corrupt.json").write_text("{ this is not json", encoding="utf-8")
    (root / "notes.txt").write_text("ignored", encoding="utf-8")
    _write_legacy(root / "_junk_test_plans_backup_20260818" / "junk.json", {
        "id": "junk", "ts": 300.0, "date": "2026-10-09", "title": "junk",
        "report": "junk", "trade_plan": [],
    }, mtime=1_700_001_000.0)


def test_legacy_import_is_non_recursive_once_and_ledger_tracked(tmp_path) -> None:
    legacy = tmp_path / "legacy"
    _legacy_fixture(legacy)
    database = tmp_path / "isolated" / "axiom.db"

    store = PlanStore(db_path=database, legacy_root=legacy)
    rows = store.list()
    # Only the direct *.json documents: the junk subdirectory contributed nothing
    # (97 such files in the real data_cache), the corrupt file and the non-JSON
    # file are skipped, and the newer mtime lists first.
    assert [r["id"] for r in rows] == ["newer", "older"]
    assert store.get("junk") is None
    assert not any(r["id"] == "junk" for r in rows)

    # The run timestamps these docs never carried still project the ts fallback.
    older = next(r for r in rows if r["id"] == "older")
    assert older["run_started_at"] == 100.0 and older["run_finished_at"] == 100.0
    assert older["latest_evaluation"]["date"] == "2026-10-10"
    assert older["n_ideas"] == 1

    # get() round-trips the document: the bulky fields are identical to the JSON.
    source = json.loads((legacy / "older.json").read_text(encoding="utf-8"))
    doc = store.get("older")
    assert doc["report"] == source["report"]
    assert doc["market_report"] == source["market_report"]
    assert doc["trade_plan"] == source["trade_plan"]
    assert doc["evaluations"] == source["evaluations"]

    with db.connect(database) as conn:
        ledger = {
            row["key"]: row["rows"]
            for row in conn.execute("SELECT key, rows FROM legacy_imports").fetchall()
        }
    assert ledger[f"plans:{legacy / 'newer.json'}"] == 1
    assert ledger[f"plans:{legacy / 'older.json'}"] == 1
    assert not any("_junk_test_plans_backup" in key for key in ledger)
    assert not any("corrupt.json" in key for key in ledger)
    assert len(ledger) == 2

    # A second store over the same database imports nothing (the ledger wins).
    again = PlanStore(db_path=database, legacy_root=legacy)
    assert len(again.list()) == 2
    with db.connect(database) as conn:
        count = conn.execute("SELECT COUNT(*) AS c FROM plans").fetchone()["c"]
        ledger_rows = conn.execute("SELECT COUNT(*) AS c FROM legacy_imports").fetchone()["c"]
    assert count == 2 and ledger_rows == 2


def test_store_without_legacy_root_imports_nothing(tmp_path) -> None:
    """An explicitly isolated store stays empty (tests rely on this), even with
    JSON documents sitting in the directory it is rooted at."""
    root = tmp_path / "plans"
    _write_legacy(root / "would-be-legacy.json", {"id": "legacy", "report": "x"}, mtime=1.0)

    store = PlanStore(root=root)
    assert store.legacy_root is None
    assert store.list() == []
    assert store.get("legacy") is None


def test_constructor_convention_isolates_and_shares_the_database(tmp_path) -> None:
    """An explicit root => ``<root>.parent / "axiom.db"``, the same database the
    other SQLite stores in that tmp_path use (the suite's isolation contract)."""
    plans = PlanStore(root=tmp_path / "plans")
    sessions = SessionStore(root=tmp_path / "sessions")
    assert plans.db_path == tmp_path / "axiom.db"
    assert sessions.db_path == plans.db_path
    assert plans.legacy_root is None


def test_monkeypatched_default_root_cannot_reach_the_application_database(
    tmp_path, monkeypatch
) -> None:
    """A store rooted at a *patched* ``DEFAULT_ROOT`` is still isolated.

    ``test_evidence.py`` patches ``app.agent.plan.DEFAULT_ROOT`` and then passes
    that very path as an explicit root. Recognising "the default store" by
    reading the module global at call time sent such a write to the real
    application database (two junk test plans landed on the user's Plans page).
    """
    import app.agent.plan as plan_mod

    root = tmp_path / "plans2"
    monkeypatch.setattr(plan_mod, "DEFAULT_ROOT", root)
    store = plan_mod.PlanStore(root=root)

    assert store.db_path == tmp_path / "axiom.db"
    assert store.db_path != db.default_db_path()
    assert store.legacy_root is None
    store.create(title="P", report="r")
    assert [r["title"] for r in store.list()] == ["P"]


# --------------------------------------------------------------- the schema ---


def test_claim_execution_is_one_shot_and_released_on_failure(tmp_path) -> None:
    """A plan is sent once; a failed attempt can be retried, a placed one cannot."""
    store = PlanStore(root=tmp_path / "plans")
    pid = store.create(title="Desk", report="body")["id"]

    first = store.claim_execution(pid, token="tok-1", mode="paper")
    assert first["claimed"] is True
    second = store.claim_execution(pid, token="tok-2", mode="paper")
    assert second["claimed"] is False and "already sent" in second["reason"]

    # A preflight failure releases the claim so the user can fix the plan and retry.
    assert store.finish_execution(pid, "tok-1", status="failed", error="no broker position")
    third = store.claim_execution(pid, token="tok-3", mode="paper")
    assert third["claimed"] is True

    # Once at least one order was placed, the plan is closed to another send.
    assert store.finish_execution(pid, "tok-3", status="placed", summary={"placed": 1})
    fourth = store.claim_execution(pid, token="tok-4", mode="paper")
    assert fourth["claimed"] is False
    assert store.get(pid)["execution"]["status"] == "placed"


def test_a_stale_placing_claim_can_be_reclaimed(tmp_path) -> None:
    store = PlanStore(root=tmp_path / "plans")
    pid = store.create(title="Desk", report="body")["id"]
    assert store.claim_execution(pid, token="crashed", mode="paper")["claimed"] is True
    retry = store.claim_execution(pid, token="fresh", mode="paper", stale_after_s=0)
    assert retry["claimed"] is True


def test_plans_table_is_strict_with_the_expected_columns_and_indexes(tmp_path) -> None:
    store = PlanStore(root=tmp_path / "plans")
    store.list()  # touching the store runs the migration
    with db.connect(store.db_path) as conn:
        assert db.table_exists(conn, "plans")
        assert db.table_is_strict(conn, "plans")
        assert db.table_columns(conn, "plans") == {
            "id", "seq", "updated_at", "ts", "date", "kind", "title", "symbol",
            "session_id", "run_started_at", "run_finished_at", "n_ideas",
            "report_preview", "latest_evaluation", "doc",
            # added by the multi-user migration so per-user isolation can be turned
            # on later without a schema change (every row is shared for now)
            "owner_user",
            # added by the v12 audit migration: which build/commit/prompt set
            # produced this published plan (research reproducibility)
            "app_version", "git_sha", "prompt_bundle",
        }
        indexes = {
            row["name"] for row in conn.execute("SELECT name FROM pragma_index_list('plans')")
        }
    assert {"idx_plans_updated", "idx_plans_kind", "idx_plans_date"} <= indexes
