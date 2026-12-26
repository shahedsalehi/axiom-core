"""Per-role episodic memory tests: each debate persona (bull/bear) learns from
ITS OWN track record.

Covers EpisodeStore roles round-trip, per-role correctness merging, role_context
rendering, stats_by_role, debate.run_debate dict-episodes support (backward
compatible with the shared string), and runner episode recording carrying roles.
Stores are tmp-isolated by the autouse conftest fixture.
"""

from __future__ import annotations

import json
import time


# ---------------------------------------------------------------------------
# fake clients (patterns from test_debate.py / test_debate_integration.py)
# ---------------------------------------------------------------------------


class _RoutingClient:
    """Fake LLM client that routes by system prompt and records user content
    per debate role, so tests can assert who saw which track record."""

    api = "gemini"

    def __init__(self, manager_continue: bool = False):
        self.manager_continue = manager_continue
        self.bull_users: list[str] = []
        self.bear_users: list[str] = []
        self.manager_users: list[str] = []

    def chat(self, messages, tools):
        system = messages[0]["content"].lower()
        user = messages[1]["content"]
        if "research manager" in system:
            self.manager_users.append(user)
            raw = json.dumps(
                {
                    "summary": "s",
                    "stance": "mixed",
                    "strongest_bull": "sb",
                    "strongest_bear": "sr",
                    "confidence_delta": 0.1,
                    "continue": self.manager_continue,
                }
            )
        elif "bull researcher" in system:
            self.bull_users.append(user)
            raw = '{"arguments": ["momentum intact"], "key_evidence": [], "confidence": 7}'
        else:
            self.bear_users.append(user)
            raw = '{"arguments": ["overfit risk"], "key_evidence": [], "confidence": 4}'
        return {"raw": raw}


class _MockRunnerClient:
    """Mock-api client: debate short-circuits to the deterministic canned
    debate (usable bull/bear turns), mirroring test_debate_integration."""

    api = "mock"

    def __init__(self):
        self.calls = 0

    def chat(self, messages, tools):
        self.calls += 1
        return {"report": "# Brief\n\nSome analysis.\n"}


def _mk_runner(tmp_path, kind="morning"):
    from app.agent.config import AgentConfig
    from app.agent.runner import AgentRunner
    from app.agent.store import SessionStore

    cfg = AgentConfig(path=tmp_path / "agent.json")
    cfg.update({"provider": "mock"})
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "t", "objective": "o", "kind": kind, "symbols": ["XYZ"]})
    r = AgentRunner(cfg, store, sid)
    r.client = _MockRunnerClient()
    return r, store, sid


# ---------------------------------------------------------------------------
# EpisodeStore storage: isolated SQLite db, pinned record shape, legacy import
# ---------------------------------------------------------------------------


def test_episode_record_key_set_is_pinned(tmp_path):
    """The episode record shape is what every caller (and the doc ``doc`` arrays)
    is read back as — the 9 keys ``add()`` writes, from columns + ``doc``."""
    from app.agent.knowledge import EpisodeStore

    es = EpisodeStore(path=tmp_path / "episodes.json")
    rec = es.add(
        ts=time.time(),
        kind="debate",
        symbols=["NVDA"],
        stance="bullish",
        ideas=[{"symbol": "NVDA", "side": "long"}],
        roles=[{"role": "bull", "claim": "breakout", "confidence": 7}],
        session_id="shape",
    )
    keys = {"id", "ts", "kind", "symbols", "stance", "ideas", "roles", "session_id", "outcomes"}
    assert set(rec) == keys
    assert set(es.for_symbols(["NVDA"])[0]) == keys
    assert es.for_symbols(["NVDA"])[0] == rec  # read-back == what add() returned
    assert set(es._load()[0]) == keys


def test_episode_store_sqlite_path_is_isolated(tmp_path):
    """An explicit path resolves to an isolated database beside it (tmp_path)."""
    from app.agent.knowledge import EpisodeStore

    es = EpisodeStore(path=tmp_path / "episodes.json")
    assert es.db_path == tmp_path / "axiom.db"
    assert es.legacy_path is None  # an isolated store imports nothing

    es.add(ts=time.time(), kind="debate", symbols=["SPY"], session_id="iso")
    assert len(es.for_symbols(["SPY"])) == 1
    assert not (tmp_path / "episodes.json").exists()
    assert {p.name for p in tmp_path.iterdir()} <= {
        "axiom.db",
        "axiom.db-wal",
        "axiom.db-shm",
        # conftest redirects the DEFAULT database into its own directory
        "app",
    }


def test_episode_legacy_json_imported_once(tmp_path, monkeypatch):
    """The default store imports its legacy array once, verbatim, in order."""
    import app.agent.knowledge as knowledge_mod
    from app.core import db

    now = time.time()
    legacy = tmp_path / "legacy_episodes.json"
    legacy.write_text(
        json.dumps(
            [
                {
                    "id": "e1",
                    "ts": now - 60,
                    "kind": "debate",
                    "symbols": ["NVDA"],
                    "stance": "bullish",
                    "ideas": [{"symbol": "NVDA", "side": "long", "risk_score": 8.7, "sizing": "skip"}],
                    "roles": [{"role": "bull", "claim": "breakout", "confidence": 7}],
                    "session_id": "s1",
                    "outcomes": [],
                },
                {
                    "id": "e2",
                    "ts": now - 120,
                    "kind": "debate",
                    "symbols": ["SPY"],
                    "stance": "bearish",
                    "ideas": [],
                    "roles": [],
                    "session_id": "s2",
                    "outcomes": [{"symbol": "SPY", "correct": False}],
                },
            ]
        ),
        encoding="utf-8",
    )
    database = tmp_path / "app.db"
    monkeypatch.setenv("AXIOM_DATABASE_URL", f"sqlite:///{database.as_posix()}")
    # The default store's legacy source is the frozen module constant.
    monkeypatch.setattr(knowledge_mod, "_LEGACY_EPISODES_FILE", legacy)

    store = knowledge_mod.REAL_EPISODE_STORE()  # no path -> the application database
    assert store.db_path is None
    rows = store._load()
    assert [r["id"] for r in rows] == ["e1", "e2"]  # array order, newest first
    # The arrays add() would normalise survive the import verbatim.
    assert rows[0]["ideas"] == [
        {"symbol": "NVDA", "side": "long", "risk_score": 8.7, "sizing": "skip"}
    ]
    assert rows[0]["roles"] == [{"role": "bull", "claim": "breakout", "confidence": 7}]
    assert rows[1]["outcomes"] == [{"symbol": "SPY", "correct": False}]
    # ...and they still feed the normal read paths.
    assert [r["id"] for r in store.for_symbols(["nvda"])] == ["e1"]
    assert store.stats(symbols=["SPY"]) == {"n": 1, "hits": 0, "misses": 1, "hit_rate": 0.0}

    # A fresh instance must not import the same file a second time.
    assert len(knowledge_mod.REAL_EPISODE_STORE()._load()) == 2
    with db.connect(database) as conn:
        ledger = conn.execute(
            "SELECT rows FROM legacy_imports WHERE key = :key", {"key": f"episodes:{legacy}"}
        ).fetchone()
    assert ledger["rows"] == 2


# ---------------------------------------------------------------------------
# EpisodeStore: add()/roles round-trip + update_outcome(roles_correct=...)
# ---------------------------------------------------------------------------


def test_add_roles_roundtrip(tmp_path):
    from app.agent.knowledge import EpisodeStore

    es = EpisodeStore(path=tmp_path / "episodes.json")
    rec = es.add(
        ts=time.time(),
        kind="debate",
        symbols=["NVDA"],
        stance="bullish",
        ideas=[{"symbol": "NVDA", "side": "long"}],
        roles=[
            {"role": "bull", "claim": 'breakout over 170 with volume', "confidence": 7},
            {"role": "bear", "claim": "exhaustion wick", "confidence": 5.5},
        ],
        session_id="s1",
    )
    assert [r["role"] for r in rec["roles"]] == ["bull", "bear"]
    assert rec["roles"][0]["claim"] == "breakout over 170 with volume"
    assert rec["roles"][0]["confidence"] == 7.0
    assert rec["roles"][1]["confidence"] == 5.5
    # round-trips through disk
    got = es.for_symbols(["NVDA"])[0]
    assert got["roles"][1]["claim"] == "exhaustion wick"
    # junk entries are dropped / normalized
    rec2 = es.add(
        ts=time.time(),
        kind="debate",
        symbols=["AAA"],
        roles=[None, {"claim": "no role"}, {"role": " BULL ", "claim": " x "}],
    )
    assert len(rec2["roles"]) == 1
    assert rec2["roles"][0]["role"] == "bull"
    # default: empty roles list
    rec3 = es.add(ts=time.time(), kind="debate", symbols=["BBB"])
    assert rec3["roles"] == []


def test_update_outcome_roles_correct_flips(tmp_path):
    from app.agent.knowledge import EpisodeStore

    es = EpisodeStore(path=tmp_path / "episodes.json")
    rec = es.add(
        ts=time.time(),
        kind="debate",
        symbols=["NVDA"],
        stance="bullish",
        roles=[
            {"role": "bull", "claim": "breakout", "confidence": 7},
            {"role": "bear", "claim": "doom", "confidence": 6},
        ],
        session_id="s1",
    )
    # bull was right => bear was wrong on the same directional thesis
    assert (
        es.update_outcome(
            rec["id"],
            [{"symbol": "NVDA", "side": "long", "realized_return_pct": 2.0, "correct": True}],
            roles_correct={"bull": True, "bear": False},
        )
        is True
    )
    got = es.for_symbols(["NVDA"])[0]
    by_role = {r["role"]: r for r in got["roles"]}
    assert by_role["bull"]["correct"] is True
    assert by_role["bear"]["correct"] is False

    # re-evaluation flips both
    assert es.update_outcome(
        rec["id"],
        [{"symbol": "NVDA", "correct": False}],
        roles_correct={"bull": False, "bear": True},
    ) is True
    got2 = es.for_symbols(["NVDA"])[0]
    by_role2 = {r["role"]: r for r in got2["roles"]}
    assert by_role2["bull"]["correct"] is False
    assert by_role2["bear"]["correct"] is True

    # legacy record WITHOUT roles stays untouched by roles_correct
    old = es.add(ts=time.time(), kind="debate", symbols=["OLD"], session_id="old")
    items = es._load()
    for it in items:
        if it["id"] == old["id"]:
            it.pop("roles", None)
    es._save(items)
    assert es.update_outcome(
        old["id"],
        [{"symbol": "OLD", "correct": True}],
        roles_correct={"bull": True, "bear": False},
    ) is True
    legacy = es.for_symbols(["OLD"])[0]
    assert legacy.get("roles") in ([], None)


def test_update_outcome_roles_correct_ignores_unknown_roles(tmp_path):
    from app.agent.knowledge import EpisodeStore

    es = EpisodeStore(path=tmp_path / "episodes.json")
    rec = es.add(
        ts=time.time(),
        kind="debate",
        symbols=["A"],
        roles=[{"role": "manager", "claim": "c"}],
        session_id="s",
    )
    assert es.update_outcome(rec["id"], [{"symbol": "A", "correct": True}], roles_correct={"bull": True}) is True
    got = es.for_symbols(["A"])[0]
    assert got["roles"][0].get("correct") is None  # non-bull/bear entry untouched


# ---------------------------------------------------------------------------
# role_context
# ---------------------------------------------------------------------------


def _seed_two_role_episode(es, sym="NVDA", bull_ret=-3.1):
    return es.add(
        ts=time.time() - 7 * 86400,
        kind="debate",
        symbols=[sym],
        stance="bullish",
        ideas=[{"symbol": sym, "side": "long"}],
        roles=[
            {"role": "bull", "claim": "breakout over 170 with volume", "confidence": 7},
            {"role": "bear", "claim": "blowoff exhaustion", "confidence": 8},
        ],
        session_id="seeded",
    )


def test_role_context_hit_miss_lines_and_role_filtering(tmp_path):
    from app.agent.knowledge import EpisodeStore

    es = EpisodeStore(path=tmp_path / "episodes.json")
    rec = _seed_two_role_episode(es, bull_ret=-3.1)
    es.update_outcome(
        rec["id"],
        [{"symbol": "NVDA", "side": "long", "realized_return_pct": -3.1, "correct": False}],
        roles_correct={"bull": False, "bear": True},
    )

    bull_ctx = es.role_context("bull", ["nvda"])  # case-insensitive symbols
    lines = bull_ctx.splitlines()
    assert lines[0].startswith("Your past 1 calls as the bull researcher:")
    assert "0 hits, 1 misses." in lines[0]
    body = "\n".join(lines[1:])
    assert "- " in body and "NVDA long" in body
    assert 'claimed "breakout over 170 with volume"' in body
    assert "(conf 7)" in body
    assert "MISS (-3.1%)" in body
    assert "HIT" not in body

    bear_ctx = es.role_context("bear", ["NVDA"])
    assert "as the bear researcher" in bear_ctx
    assert "1 hits, 0 misses." in bear_ctx
    assert 'claimed "blowoff exhaustion"' in bear_ctx
    assert "HIT (-3.1%)" in bear_ctx
    assert "breakout over 170" not in bear_ctx  # bull claim filtered out of bear view

    # symbol filter excludes unrelated episodes entirely
    assert es.role_context("bull", ["TSLA"]) == ""
    # unknown role -> ""
    assert es.role_context("", ["NVDA"]) == ""


def test_role_context_falls_back_to_unscored_calls(tmp_path):
    from app.agent.knowledge import EpisodeStore

    es = EpisodeStore(path=tmp_path / "episodes.json")
    rec = _seed_two_role_episode(es)  # initially never evaluated
    ctx = es.role_context("bull", ["NVDA"])
    assert 'claimed "breakout over 170 with volume"' in ctx
    assert "(conf 7)" in ctx
    assert "HIT" not in ctx and "MISS" not in ctx
    assert "hits," not in ctx  # no accuracy counts yet

    # once ANY call is scored, a newer UNSCORED call does not dilute the view:
    # only episodes WITH role outcomes are shown
    es.update_outcome(
        rec["id"],
        [{"symbol": "NVDA", "side": "long", "realized_return_pct": -3.1, "correct": False}],
        roles_correct={"bull": False, "bear": True},
    )
    es.add(
        ts=time.time(),
        kind="debate",
        symbols=["MSFT"],
        stance="bullish",
        ideas=[{"symbol": "MSFT", "side": "long"}],
        roles=[{"role": "bull", "claim": "earnings drift", "confidence": 6}],
        session_id="unscored",
    )
    mixed = es.role_context("bull", ["NVDA", "MSFT"])
    assert "Your past 1 calls as the bull researcher: 0 hits, 1 misses." in mixed
    assert "breakout over 170" in mixed
    assert "MISS (-3.1%)" in mixed
    assert "earnings drift" not in mixed

    # score MSFT too -> both appear, newest first
    rec2 = es.for_symbols(["MSFT"])[0]
    es.update_outcome(rec2["id"], [{"symbol": "MSFT", "correct": True}], roles_correct={"bull": True, "bear": False})
    both = es.role_context("bull", ["NVDA", "MSFT"])
    b_lines = both.splitlines()
    assert b_lines[0].startswith("Your past 2 calls as the bull researcher: 1 hits, 1 misses.")
    assert "MSFT" in b_lines[1] and "HIT" in b_lines[1]
    assert "NVDA" in b_lines[2] and "MISS" in b_lines[2]

    # limit caps listed calls (header + N lines)
    limited = es.role_context("bull", ["NVDA", "MSFT"], limit=1)
    assert len(limited.splitlines()) == 2


def test_role_context_empty_store(tmp_path):
    from app.agent.knowledge import EpisodeStore

    es = EpisodeStore(path=tmp_path / "none.json")
    assert es.role_context("bull", ["NVDA"]) == ""
    # episode exists but has no roles at all -> nothing for either side
    es.add(ts=time.time(), kind="debate", symbols=["AAPL"], session_id="x")
    assert es.role_context("bull", ["AAPL"]) == ""
    assert es.role_context("bear", ["AAPL"]) == ""


# ---------------------------------------------------------------------------
# stats_by_role
# ---------------------------------------------------------------------------


def test_stats_by_role_math_and_empty_window(tmp_path):
    from app.agent.knowledge import EpisodeStore

    es = EpisodeStore(path=tmp_path / "episodes.json")
    # empty window
    st0 = es.stats_by_role(days=90)
    assert st0 == {
        "bull": {"n": 0, "hits": 0, "misses": 0, "hit_rate": None},
        "bear": {"n": 0, "hits": 0, "misses": 0, "hit_rate": None},
    }

    now = time.time()
    r1 = es.add(
        ts=now - 10 * 86400,
        kind="debate",
        symbols=["NVDA"],
        roles=[{"role": "bull", "claim": "b1"}, {"role": "bear", "claim": "br1"}],
        session_id="e1",
    )
    es.update_outcome(r1["id"], [{"symbol": "NVDA", "correct": True}], roles_correct={"bull": True, "bear": False})
    r2 = es.add(
        ts=now - 20 * 86400,
        kind="debate",
        symbols=["TSLA"],
        roles=[{"role": "bull", "claim": "b2"}, {"role": "bear", "claim": "br2"}],
        session_id="e2",
    )
    es.update_outcome(r2["id"], [{"symbol": "TSLA", "correct": False}], roles_correct={"bull": False, "bear": True})
    r3 = es.add(
        ts=now,
        kind="debate",
        symbols=["QQQ"],
        roles=[{"role": "bull", "claim": "b3"}],
        session_id="e3",
    )
    es.update_outcome(r3["id"], [{"symbol": "QQQ", "correct": True}], roles_correct={"bull": True, "bear": False})

    st = es.stats_by_role(days=90)
    assert st["bull"] == {"n": 3, "hits": 2, "misses": 1, "hit_rate": round(2 / 3, 4)}
    assert st["bear"] == {"n": 2, "hits": 1, "misses": 1, "hit_rate": 0.5}

    # unscored role entries never count
    es.add(ts=now, kind="debate", symbols=["SPY"], roles=[{"role": "bull", "claim": "fresh"}], session_id="fresh")
    st_fresh = es.stats_by_role(days=90)
    assert st_fresh["bull"]["n"] == 3

    # old outcomes fall out of a short window
    st_week = es.stats_by_role(days=7)
    assert st_week["bull"]["n"] == 1 and st_week["bull"]["hit_rate"] == 1.0
    assert st_week["bear"]["n"] == 0 and st_week["bear"]["hit_rate"] is None


# ---------------------------------------------------------------------------
# debate.run_debate: dict episodes (role-split) + string backward compat
# ---------------------------------------------------------------------------


def test_run_debate_accepts_role_split_episode_dict():
    from app.agent.debate import run_debate

    c = _RoutingClient(manager_continue=False)
    episodes = {"bull": "BULL-ONLY TRACK RECORD", "bear": "BEAR-ONLY TRACK RECORD"}
    r = run_debate(c, "report", {"objective": "x"}, [], rounds=1, episodes=episodes)
    assert "error" not in r and r["rounds"] == 1
    assert "## Your track record so far" in c.bull_users[0]
    assert "BULL-ONLY TRACK RECORD" in c.bull_users[0]
    assert "BEAR-ONLY TRACK RECORD" not in c.bull_users[0]
    assert "BEAR-ONLY TRACK RECORD" in c.bear_users[0]
    assert "BULL-ONLY TRACK RECORD" not in c.bear_users[0]
    assert "track record" not in c.manager_users[0]  # manager stays clean


def test_run_debate_dict_missing_role_key_degrades_to_no_block():
    from app.agent.debate import run_debate

    c = _RoutingClient(manager_continue=False)
    r = run_debate(c, "report", {}, [], rounds=1, episodes={"bull": "ONLY THE BULL BLOCK"})
    assert "error" not in r
    assert "ONLY THE BULL BLOCK" in c.bull_users[0]
    assert "track record" not in c.bear_users[0]


def test_run_debate_string_episodes_still_shared_backward_compat():
    from app.agent.debate import run_debate

    c = _RoutingClient(manager_continue=False)
    eps = "SHARED TRACK RECORD BLOCK"
    r = run_debate(c, "report", {}, [], rounds=1, episodes=eps)
    assert "error" not in r
    for prompt in (c.bull_users[0], c.bear_users[0]):
        assert "## Your track record so far" in prompt
        assert eps in prompt


def test_run_debate_no_episodes_no_track_record_section():
    from app.agent.debate import run_debate

    c = _RoutingClient(manager_continue=False)
    run_debate(c, "report", {}, [], rounds=1, episodes="")
    assert all("track record" not in u for u in c.bull_users + c.bear_users)


# ---------------------------------------------------------------------------
# runner wiring: role-specific injection + roles recorded on the episode
# ---------------------------------------------------------------------------


def test_runner_run_debate_injects_per_role_blocks(monkeypatch, tmp_path):
    """_run_debate builds {"bull": ..., "bear": ...} from role_context and the
    personas each see only their own history."""
    import app.agent.knowledge as kmod

    r, _, _ = _mk_runner(tmp_path, kind="morning")

    class _SpyDebateStore:
        def __init__(self):
            self.seen = []

        def role_context(self, role, symbols, limit=8):
            self.seen.append((role, tuple(symbols)))
            return "{}-ONLY CONTEXT FOR {}".format(role.upper(), ",".join(symbols))

    spy = _SpyDebateStore()
    monkeypatch.setattr(kmod, "EpisodeStore", lambda path=None: spy)

    # real debate module runs against the routing client
    r.client = _RoutingClient(manager_continue=False)
    res = r._run_debate("report text")
    assert isinstance(res, dict) and res.get("rounds") == 1
    assert ("bull", ("XYZ",)) in spy.seen and ("bear", ("XYZ",)) in spy.seen
    assert "BULL-ONLY CONTEXT FOR XYZ" in r.client.bull_users[0]
    assert "BEAR-ONLY CONTEXT FOR XYZ" not in r.client.bull_users[0]
    assert "BEAR-ONLY CONTEXT FOR XYZ" in r.client.bear_users[0]
    assert "BULL-ONLY CONTEXT FOR XYZ" not in r.client.bear_users[0]


def test_runner_records_roles_in_episode(monkeypatch, tmp_path):
    """End-to-end morning run: the recorded debate episode carries each
    persona's last-round claim + confidence."""
    import app.agent.runner as runner_mod
    from app.agent.config import AgentConfig
    from app.agent.knowledge import EpisodeStore
    from app.agent.store import SessionStore

    monkeypatch.setattr(runner_mod, "make_client", lambda cfg: _MockRunnerClient())
    cfg = AgentConfig(path=tmp_path / "agent.json")
    cfg.update({"provider": "mock"})
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "Morning Brief", "objective": "o", "kind": "morning", "symbols": ["XYZ"]})
    res = runner_mod.run_agent(cfg, store, sid)
    assert res["status"] == "done"

    eps = EpisodeStore(path=tmp_path / "episodes.json")
    rows = eps.for_symbols(["XYZ"])
    assert len(rows) == 1
    roles = rows[0].get("roles") or []
    assert [r["role"] for r in roles] == ["bull", "bear"]
    for r in roles:
        assert "scripted" in r["claim"]
        assert r["confidence"] == 5.0
        assert len(r["claim"]) <= 220
    assert store.get(sid).get("episode_id") == rows[0]["id"]

    # the recorded episode feeds back into BOTH role contexts
    bull_ctx = eps.role_context("bull", ["XYZ"])
    bear_ctx = eps.role_context("bear", ["XYZ"])
    assert "as the bull researcher" in bull_ctx and "scripted" in bull_ctx
    assert "as the bear researcher" in bear_ctx and "scripted" in bear_ctx


def test_runner_recording_without_turns_omits_roles(monkeypatch, tmp_path):
    """When the debate produced no usable turns (failed pass), any recorded
    episode carries no roles at all."""
    import app.agent.debate as debate_mod
    import app.agent.runner as runner_mod
    from app.agent.config import AgentConfig
    from app.agent.knowledge import EpisodeStore
    from app.agent.store import SessionStore

    monkeypatch.setattr(runner_mod, "make_client", lambda cfg: _MockRunnerClient())
    monkeypatch.setattr(debate_mod, "run_debate", lambda *a, **k: None)  # failed pass

    cfg = AgentConfig(path=tmp_path / "agent.json")
    cfg.update({"provider": "mock"})
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "Morning Brief", "objective": "o", "kind": "morning", "symbols": ["XYZ"]})
    res = runner_mod.run_agent(cfg, store, sid)
    assert res["status"] == "done"
    rows = EpisodeStore(path=tmp_path / "episodes.json").for_symbols(["XYZ"])
    assert all(not (r.get("roles") or []) for r in rows)



def test_full_loop_record_then_score_then_inject(tmp_path):
    """Integration of the whole feature without the runner: record an episode
    with roles, score it via roles_correct, verify stats_by_role and both
    role_context blocks."""
    from app.agent.knowledge import EpisodeStore

    es = EpisodeStore(path=tmp_path / "episodes.json")
    rec = es.add(
        ts=time.time(),
        kind="debate",
        symbols=["XYZ"],
        stance="bullish",
        ideas=[{"symbol": "XYZ", "side": "long"}],
        roles=[
            {"role": "bull", "claim": "momentum intact", "confidence": 7},
            {"role": "bear", "claim": "overfit risk", "confidence": 4},
        ],
        session_id="loop",
    )
    es.update_outcome(
        rec["id"],
        [{"symbol": "XYZ", "side": "long", "realized_return_pct": -1.2, "correct": False}],
        roles_correct={"bull": False, "bear": True},
    )
    st = es.stats_by_role(days=90)
    assert st["bull"]["hits"] == 0 and st["bull"]["misses"] == 1
    assert st["bear"]["hits"] == 1 and st["bear"]["misses"] == 0
    bull_ctx = es.role_context("bull", ["XYZ"])
    bear_ctx = es.role_context("bear", ["XYZ"])
    assert "MISS (-1.2%)" in bull_ctx and "overfit risk" not in bull_ctx
    assert "HIT (-1.2%)" in bear_ctx and "momentum intact" not in bear_ctx
