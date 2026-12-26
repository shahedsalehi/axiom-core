"""The shipped series-priors template must actually validate.

This guards a bug that shipped and was invisible: the tracked template used
``"freq": "daily"``, but ``_infer_freq`` only ever returns ``1D`` / ``1W`` / ``1M``
(the tag has been ``1D`` since the feature's original commit, which is also what the
test suite asserted). A value that cannot match is worse than a missing one: with
``AXIOM_PRIORS_ENABLED=1`` every symbol would raise a ``freq_mismatch`` warning, and
the feature's whole point — quiet, trustworthy sanity warnings — would be inverted
into noise.

There was a second, subtler problem: a duplicate template lived at
``backend/data_cache/config/series_priors.example.json``. The loader searches the
backend directory FIRST, so that stale copy shadowed the current one on a fresh
clone, where the live file is absent and the template is all that resolves.

Both are pinned here, because both were invisible until the flag was switched on.
"""

from __future__ import annotations

import json
import pathlib

import pandas as pd
import pytest

from app.data import series_priors as sp

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SHIPPED = REPO_ROOT / "data_cache" / "config" / "series_priors.example.json"

#: The only labels :func:`series_priors._infer_freq` can produce.
VALID_FREQS = {"1D", "1W", "1M"}


def _daily_frame(close: float = 500.0, rows: int = 60) -> pd.DataFrame:
    idx = pd.date_range(end="2026-08-24", periods=rows, freq="B")
    return pd.DataFrame({"close": [close] * rows}, index=idx)


def test_the_shipped_template_exists_where_the_loader_looks():
    assert SHIPPED.exists(), f"shipped priors template missing at {SHIPPED}"


def test_there_is_exactly_one_template_and_it_is_the_one_that_wins():
    """A duplicate in backend/ would shadow the root copy at load time."""
    dupe = REPO_ROOT / "backend" / "data_cache" / "config" / "series_priors.example.json"
    assert not dupe.exists(), (
        f"{dupe} exists and would SHADOW {SHIPPED} — the backend config dir is "
        "searched first. Keep one template."
    )


def test_every_template_freq_is_a_value_the_validator_can_produce():
    data = json.loads(SHIPPED.read_text(encoding="utf-8"))
    prior = {k: v for k, v in data.items() if not str(k).startswith("_")}
    assert prior, "template has no symbol entries"
    offenders = {
        sym: v.get("freq")
        for sym, v in prior.items()
        if isinstance(v, dict) and v.get("freq") not in VALID_FREQS
    }
    assert not offenders, (
        f"template freq must be one of {sorted(VALID_FREQS)} (what _infer_freq "
        f"returns), but found: {offenders}"
    )


def test_no_template_symbol_would_warn_against_a_normal_daily_frame():
    """The end-to-end version: a well-formed prior must produce NO warnings.

    Exercises exactly what a user sees with ``AXIOM_PRIORS_ENABLED=1`` on a fresh
    clone, where the template is the file that resolves.
    """
    data = json.loads(SHIPPED.read_text(encoding="utf-8"))
    prior = {k: v for k, v in data.items() if not str(k).startswith("_")}
    spuriously_warned = {}
    for sym, p in prior.items():
        if not isinstance(p, dict):
            continue
        lo, hi = (p.get("price_range") or [None, None])[:2]
        if lo is None or hi is None:
            continue
        # Use a close inside the declared band so only freq/currency can complain.
        mid = (float(lo) + float(hi)) / 2
        warnings = sp.prior_warnings_for(
            sym, _daily_frame(mid), {"currency": p.get("currency", "USD")}, priors=prior
        )
        if warnings:
            spuriously_warned[sym] = warnings
    assert not spuriously_warned, (
        "a well-formed template warned on a clean daily frame: "
        f"{list(spuriously_warned)[:10]}"
    )


def test_the_meta_header_is_not_treated_as_a_symbol():
    data = json.loads(SHIPPED.read_text(encoding="utf-8"))
    assert "_meta" in data, "template lost its schema documentation header"
    assert "_meta" not in sp._symbol_priors(data)


def test_meta_keys_are_stripped_when_loading_a_file(tmp_path):
    """`_meta` is a header, not a ticker — it must not survive into the priors map."""
    p = tmp_path / "priors.json"
    p.write_text(
        json.dumps({"_meta": {"version": 1}, "AAA": {"currency": "USD", "freq": "1D"}}),
        encoding="utf-8",
    )
    loaded = sp.load_priors(p)
    assert "_meta" not in loaded
    assert "AAA" in loaded


def test_the_loader_prefers_a_live_file_over_the_template(tmp_path, monkeypatch):
    """The live override must win, or a user could never correct the template."""
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / sp.EXAMPLE_NAME).write_text(
        json.dumps({"AAA": {"currency": "USD", "freq": "1D"}}), encoding="utf-8"
    )
    (cfg / sp.LIVE_NAME).write_text(
        json.dumps({"BBB": {"currency": "CAD", "freq": "1D"}}), encoding="utf-8"
    )
    monkeypatch.setattr(sp, "_CONFIG_DIRS", [cfg])
    loaded = sp.reload_priors()
    assert "BBB" in loaded and "AAA" not in loaded


def test_a_fresh_clone_resolves_the_template(tmp_path, monkeypatch):
    """No live file at all: the template is what a new user gets, and it must work."""
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / sp.EXAMPLE_NAME).write_text(SHIPPED.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(sp, "_CONFIG_DIRS", [cfg])
    loaded = sp.reload_priors()
    assert loaded, "a fresh clone resolved NO priors from the shipped template"
    df = _daily_frame(500.0)
    warnings = sp.prior_warnings_for("SPY", df, {"currency": "USD"}, priors=loaded)
    assert warnings == [], f"shipped template warned on a clean frame: {warnings}"


@pytest.mark.parametrize("freq", ["daily", "D", "1d", "Daily"])
def test_a_non_inferable_freq_is_rejected(freq):
    """Documenting WHY the template's value is constrained, not just that it is."""
    prior = {"AAA": {"currency": "USD", "freq": freq, "price_range": [1, 1000]}}
    res = sp.check_symbol("AAA", _daily_frame(500.0), {"currency": "USD"}, priors=prior)
    assert res["freq_ok"] is False
