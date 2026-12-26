"""Tests for tools/axiom_remote.py — argparse routing and URL building."""
from __future__ import annotations

import json
import sys
from io import StringIO

import pytest

import importlib.util
import pathlib
_remote_path = pathlib.Path(__file__).resolve().parent.parent.parent / "tools" / "axiom_remote.py"
_spec = importlib.util.spec_from_file_location("axiom_remote", str(_remote_path))
ar = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ar)


class _FakeResp:
    def __init__(self, data):
        self._data = json.dumps(data).encode()

    def read(self):
        return self._data

    def decode(self):
        return json.dumps({})

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


@pytest.mark.parametrize(
    "argv,expected_path",
    [
        (["status", "abc123"], "/api/agent/sessions/abc123"),
        (["report", "xyz789"], "/api/agent/sessions/xyz789"),
    ],
)
def test_get_builds_correct_url(argv, expected_path, monkeypatch):
    captured = []

    def fake_get(path):
        captured.append(path)
        return {"status": "done", "report": "ok", "runs": 1, "updated_at": 0, "trade_plan": []}

    monkeypatch.setattr(ar, "_get", fake_get)
    monkeypatch.setattr(sys, "argv", ["axiom_remote"] + argv)
    ar.main()
    assert captured == [expected_path]


def test_trigger_posts_correct_url(monkeypatch):
    captured_path = []
    captured_body = []

    def fake_post(path, body):
        captured_path.append(path)
        captured_body.append(body)
        return {"id": "new123", "status": "queued", "title": "Test"}

    out = StringIO()
    monkeypatch.setattr(ar, "_post", fake_post)
    monkeypatch.setattr(sys, "argv", ["axiom_remote", "trigger", "morning"])
    monkeypatch.setattr(sys, "stdout", out)
    ar.main()
    assert captured_path == ["/api/agent/morning-brief"]
    assert captured_body == [{"run": True}]
    assert "new123" in out.getvalue()


def test_idea_count_defensive():
    assert ar._idea_count({"trade_plan": []}) == 0
    assert ar._idea_count({"trade_plan": [{"a": 1}]}) == 1
    assert ar._idea_count({"trade_plan": {"ideas": [{"x": 1}, {"y": 2}]}}) == 2
    assert ar._idea_count({}) == 0
    assert ar._idea_count({"trade_plan": None}) == 0
