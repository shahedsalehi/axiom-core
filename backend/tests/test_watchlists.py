"""Tests for the watchlists module.

Uses a temp path (via the `path=` argument or AXIOM_WATCHLISTS_FILE env
override) so tests never touch the real watchlists store.
"""
import os
import tempfile
from pathlib import Path

import pytest

from app.watchlists import (
    add_symbol,
    create_watchlist,
    default_watchlists_path,
    delete_watchlist,
    get_watchlist,
    load_watchlists,
    remove_symbol,
    rename_watchlist,
)


@pytest.fixture
def wl_path(tmp_path):
    """Return an empty watchlists file path that CRUD functions will use."""
    p = tmp_path / "watchlists.json"
    # seed an empty store
    if not p.exists():
        p.write_text("[]", encoding="utf-8")
    return p


def test_load_empty(wl_path):
    wl = load_watchlists(wl_path)
    assert wl == []


def test_create_and_get(wl_path):
    created = create_watchlist("Tech", ["AAPL", "MSFT"], path=wl_path)
    assert created["name"] == "Tech"
    assert created["symbols"] == ["AAPL", "MSFT"]
    got = get_watchlist("Tech", path=wl_path)
    assert got is not None
    assert got["symbols"] == ["AAPL", "MSFT"]


def test_create_persists_to_disk(wl_path):
    create_watchlist("Energy", ["XLE", "XOM"], path=wl_path)
    reloaded = load_watchlists(wl_path)
    names = [w["name"] for w in reloaded]
    assert "Energy" in names


def test_create_duplicate_name_returns_existing(wl_path):
    create_watchlist("Tech", ["AAPL"], path=wl_path)
    again = create_watchlist("Tech", ["TSLA"], path=wl_path)
    # either returns existing unchanged or the existing object; assert it exists and keeps first symbols
    assert again["symbols"] == ["AAPL"]
    existing = get_watchlist("Tech", path=wl_path)
    assert existing["symbols"] == ["AAPL"]


def test_delete_watchlist(wl_path):
    create_watchlist("A", ["AA"], path=wl_path)
    assert get_watchlist("A", path=wl_path) is not None
    assert delete_watchlist("A", path=wl_path) is True
    assert get_watchlist("A", path=wl_path) is None
    # deleting missing returns False
    assert delete_watchlist("does-not-exist", path=wl_path) is False


def test_rename_watchlist(wl_path):
    create_watchlist("Old", ["AAPL"], path=wl_path)
    renamed = rename_watchlist("Old", "New", path=wl_path)
    assert renamed is not None
    assert renamed["name"] == "New"
    assert get_watchlist("Old", path=wl_path) is None
    assert get_watchlist("New", path=wl_path) is not None


def test_add_symbol(wl_path):
    create_watchlist("T", [], path=wl_path)
    add_symbol("T", "googl", path=wl_path)  # lower-case -> normalized
    got = get_watchlist("T", path=wl_path)
    assert "GOOGL" in got["symbols"]
    # adding duplicates is idempotent
    add_symbol("T", "GOOGL", path=wl_path)
    assert got["symbols"].count("GOOGL") == 1


def test_remove_symbol(wl_path):
    create_watchlist("T", ["AAPL", "MSFT"], path=wl_path)
    remove_symbol("T", "AAPL", path=wl_path)
    got = get_watchlist("T", path=wl_path)
    assert got["symbols"] == ["MSFT"]


def test_add_symbol_missing_watchlist_returns_none(wl_path):
    assert add_symbol("nope", "AAPL", path=wl_path) is None


def test_watchlists_are_scoped_by_owner(wl_path):
    create_watchlist("Alice Tech", ["AAPL"], path=wl_path, owner="alice")
    create_watchlist("Bob Energy", ["XOM"], path=wl_path, owner="bob")
    create_watchlist("Shared", ["SPY"], path=wl_path)

    assert [w["name"] for w in load_watchlists(wl_path, owner="alice")] == [
        "Alice Tech",
        "Shared",
    ]
    assert [w["name"] for w in load_watchlists(wl_path, owner="bob")] == [
        "Bob Energy",
        "Shared",
    ]
    assert {w["name"] for w in load_watchlists(wl_path)} == {
        "Alice Tech",
        "Bob Energy",
        "Shared",
    }
    # one owner cannot reach another's list by name
    assert get_watchlist("Bob Energy", path=wl_path, owner="alice") is None
    assert get_watchlist("Alice Tech", path=wl_path, owner="alice") is not None
    # a legacy/shared list remains editable by anyone
    assert add_symbol("Shared", "QQQ", path=wl_path, owner="alice") is not None


def test_legacy_json_is_imported_once(tmp_path):
    legacy = tmp_path / "legacy-watchlists.json"
    legacy.write_text(
        '[{"name": "Old", "symbols": ["spy"], "color": "#abc"}]', encoding="utf-8"
    )
    first = load_watchlists(legacy)
    assert [w["name"] for w in first] == ["Old"]
    assert first[0]["symbols"] == ["SPY"]
    assert first[0]["owner_user"] == "legacy"
    # a second read must not duplicate the imported row
    assert len(load_watchlists(legacy)) == 1


def test_concurrent_adds_do_not_lose_symbols(wl_path):
    import threading

    create_watchlist("T", [], path=wl_path)

    def _add(i: int) -> None:
        add_symbol("T", f"S{i}", path=wl_path)

    threads = [threading.Thread(target=_add, args=(i,)) for i in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    got = get_watchlist("T", path=wl_path)
    assert len(got["symbols"]) == 10


def test_shared_watchlist_delete_is_admin_only(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from app import watchlists as wl_mod
    from app.core import accounts
    import app.main as main_mod
    from app.modules.watchlists import router as wl_router

    path = tmp_path / "wl.json"
    # The route uses the default (env-selected) database, not the explicit path.
    monkeypatch.setenv("AXIOM_WATCHLISTS_DB", str(path.with_suffix(".db")))
    wl_mod.create_watchlist("Shared", ["SPY"], path=path)
    wl_mod.create_watchlist("Mine", ["QQQ"], path=path, owner="alice")

    monkeypatch.setenv("AXIOM_AUTH_ENABLED", "1")
    monkeypatch.setattr(accounts, "auth_enabled", lambda: True)
    req = SimpleNamespace(cookies={})
    monkeypatch.setattr(
        main_mod, "_current_user", lambda request: {"username": "alice", "role": "member"}
    )

    denied = wl_router.api_watchlists_delete("Shared", req)
    assert denied.status_code == 403
    assert wl_mod.get_watchlist("Shared", path=path) is not None
    # a member may still delete their own list
    own = wl_router.api_watchlists_delete("Mine", req)
    assert own == {"deleted": True}

    monkeypatch.setattr(
        main_mod, "_current_user", lambda request: {"username": "admin", "role": "admin"}
    )
    allowed = wl_router.api_watchlists_delete("Shared", req)
    assert allowed == {"deleted": True}


def test_env_override_path():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "custom.json"
        os.environ["AXIOM_WATCHLISTS_FILE"] = str(p)
        try:
            assert default_watchlists_path() == p
        finally:
            del os.environ["AXIOM_WATCHLISTS_FILE"]
