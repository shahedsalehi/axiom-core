"""Tests for the P1-1 DAG validators (validators.py)."""

from __future__ import annotations

from types import SimpleNamespace

from app.agent import validators as V


def _task(checks, columns=()):
    return SimpleNamespace(
        checks=checks,
        produces=SimpleNamespace(columns=[SimpleNamespace(name=c) for c in columns]),
    )


def test_columns_and_date_monotonic():
    assert V.validate_columns({"a": 1, "b": 2}, ["a", "b"]) == []
    errs = V.validate_columns({"a": 1}, ["a", "b"])
    assert len(errs) == 1 and "b" in errs[0]

    good = [{"date": "2024-01-01"}, {"date": "2024-01-02"}, {"date": "2024-01-02"}]
    assert V.validate_date_monotonic(good) == []
    bad = [{"date": "2024-02-01"}, {"date": "2024-01-01"}]
    errs = V.validate_date_monotonic(bad)
    assert len(errs) == 1 and "backwards" in errs[0]


def test_no_lookahead_and_value_bounds():
    shifted = {"rows": [
        {"signal": 1, "position": 0},
        {"signal": 0, "position": 1},
        {"signal": 0, "position": 0},
        {"signal": 1, "position": 0},
    ]}
    assert V.validate_no_lookahead(shifted) == []
    same_bar = {"rows": [
        {"signal": 1, "position": 1},
        {"signal": 0, "position": 0},
        {"signal": 1, "position": 1},
        {"signal": -1, "position": -1},
    ]}
    errs = V.validate_no_lookahead(same_bar)
    assert len(errs) == 1 and "shift" in errs[0]

    assert V.validate_value_bounds([{"position": 0.5}, {"position": 0.0, "close": 100.0}]) == []
    errs = V.validate_value_bounds([{"position": 2.0, "close": 100.0}, {"position": 0.5, "close": -5.0}])
    assert len(errs) == 2
    errs = V.validate_value_bounds([{"x": 1}], bounds={"x": [0, 10]})
    assert errs == []


def test_validate_all_dispatch_and_never_raises():
    task = _task(["columns", "date_monotonic", "no_lookahead", "value_bounds"], columns=["return_pct"])
    ok_result = {
        "return_pct": 5.0,
        "rows": [
            {"date": "2024-01-01", "position": 0.0, "return_pct": 5.0},
            {"date": "2024-01-02", "position": 0.5, "return_pct": 5.0},
        ],
    }
    assert V.validate_all(ok_result, task) == []
    # garbage input yields error strings, never an exception
    assert V.validate_all(None, task) != []
    assert V.validate_all("nonsense", _task(["bogus-check"])) != []
