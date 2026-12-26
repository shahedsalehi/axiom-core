"""Tests for app.core.io_utils — atomic filesystem primitives (crash-safe writes)."""

from __future__ import annotations

import json
import threading

import pytest

from app.core import io_utils
from app.core.io_utils import atomic_write_json, atomic_write_text


def test_atomic_write_json_round_trip(tmp_path):
    target = tmp_path / "store.json"
    payload = {"a": 1, "b": ["x", None], "c": {"ts": 123.5}}
    atomic_write_json(target, payload)
    assert json.loads(target.read_text(encoding="utf-8")) == payload


def test_atomic_write_json_creates_parent_dirs(tmp_path):
    target = tmp_path / "deep" / "nested" / "dirs" / "store.json"
    atomic_write_json(target, {"ok": True})
    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True}


def test_serialization_failure_leaves_original_intact_and_no_litter(tmp_path):
    target = tmp_path / "store.json"
    original = {"keep": "me"}
    atomic_write_json(target, original)

    class Unserializable:
        def __repr__(self):  # pragma: no cover - default=str would str() this
            raise RuntimeError("nope")

    with pytest.raises(Exception):
        atomic_write_json(target, {"bad": Unserializable()})
    # original content byte-intact, no .tmp litter left behind
    assert json.loads(target.read_text(encoding="utf-8")) == original
    assert [p for p in tmp_path.iterdir() if p.suffix == ".tmp"] == []


def test_replace_failure_leaves_original_intact_and_no_litter(tmp_path, monkeypatch):
    """If os.replace fails mid-write the temp file is cleaned up, original kept."""
    target = tmp_path / "store.json"
    original = {"keep": "me"}
    atomic_write_json(target, original)

    def boom(src, dst):
        raise OSError("disk went away")

    monkeypatch.setattr(io_utils.os, "replace", boom)
    with pytest.raises(OSError):
        atomic_write_json(target, {"new": 1})
    assert json.loads(target.read_text(encoding="utf-8")) == original
    assert [p for p in tmp_path.iterdir() if p.suffix == ".tmp"] == []


def test_concurrent_writers_leave_valid_file(tmp_path):
    """2 threads x 50 writes racing on one path: the survivor must parse."""
    target = tmp_path / "raced.json"
    barrier = threading.Barrier(2)

    def writer(tag: int) -> None:
        barrier.wait()
        for i in range(50):
            atomic_write_json(target, {"tag": tag, "i": i})

    threads = [threading.Thread(target=writer, args=(t,)) for t in (0, 1)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data["tag"] in (0, 1)
    assert isinstance(data["i"], int)
    # no temp litter survived the race
    leftovers = [p for p in tmp_path.iterdir() if p.suffix == ".tmp"]
    assert leftovers == []


def test_os_replace_is_used(tmp_path, monkeypatch):
    """The atomic rename goes through os.replace (spy assertion)."""
    seen = []
    real_replace = io_utils.os.replace

    def spy(src, dst):
        seen.append((str(src), str(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(io_utils.os, "replace", spy)
    target = tmp_path / "spied.json"
    atomic_write_text(target, "hello")
    assert len(seen) == 1
    src, dst = seen[0]
    assert dst == str(target)
    assert src.endswith(".tmp") and str(target.parent) in src
    assert target.read_text(encoding="utf-8") == "hello"


def test_atomic_write_text_encoding_round_trip(tmp_path):
    target = tmp_path / "unicode.txt"
    text = "café ☕ naïve\nsecond line"
    atomic_write_text(target, text)
    assert target.read_text(encoding="utf-8") == text
