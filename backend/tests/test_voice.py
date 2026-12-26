"""Tests for the voice briefing module (feature #15).

All TTS backends are mocked — no live synthesis, no network. The real
SessionStore is replaced so these tests never touch real brief data.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app import voice
from app.data import http_client


@pytest.fixture
def fake_brief():
    return {
        "id": "abc123",
        "created_at": 1_700_000_000.0,
        "brief": {"title": "Morning Brief — 2026-08-17", "kind": "morning"},
        "report": "# Morning Brief\n\nGood morning. SPY is up.",
    }


class _EmptyStore:
    def list(self):
        return []


class _OneBriefStore:
    def __init__(self, session):
        self._session = session

    def list(self):
        return [{
            "id": "abc123",
            "kind": "morning",
            "title": "Morning Brief — 2026-08-17",
        }]

    def get(self, sid):
        return self._session


def test_latest_brief_text_empty_store(monkeypatch):
    monkeypatch.setattr(voice, "SessionStore", lambda: _EmptyStore())
    assert voice.latest_brief_text() is None


def test_latest_brief_text_returns_report(monkeypatch, fake_brief):
    monkeypatch.setattr(voice, "SessionStore", lambda: _OneBriefStore(fake_brief))
    assert voice.latest_brief_text() == "# Morning Brief\n\nGood morning. SPY is up."


def test_synthesize_graceful_when_tts_unavailable(monkeypatch, tmp_path):
    """edge-tts import fails AND SAPI fails -> ok=False, never raises."""
    monkeypatch.setattr(voice, "AUDIO_DIR", tmp_path)
    monkeypatch.setattr(voice, "AUDIO_FILE", tmp_path / "briefing.mp3")
    monkeypatch.setattr(voice, "WAV_FILE", tmp_path / "briefing.wav")

    def _fail_edge(text, voice_, path):
        raise ImportError("no edge_tts installed")

    def _fail_sapi(text, path):
        raise RuntimeError("no SAPI")

    monkeypatch.setattr(voice, "_save_edge_tts", _fail_edge)
    monkeypatch.setattr(voice, "_save_sapi", _fail_sapi)

    res = voice.synthesize("Good morning, traders.")
    assert res["ok"] is False
    assert res["path"] is None
    assert "TTS unavailable" in res["note"]


def test_synthesize_empty_text():
    res = voice.synthesize("   ")
    assert res["ok"] is False
    assert res["path"] is None


def test_synthesize_ok_via_edge_tts(monkeypatch, tmp_path):
    monkeypatch.setattr(voice, "AUDIO_DIR", tmp_path)
    mp3 = tmp_path / "briefing.mp3"
    monkeypatch.setattr(voice, "AUDIO_FILE", mp3)

    def _fake_edge(text, voice_, path):
        Path(path).write_bytes(b"MP3DATA")

    monkeypatch.setattr(voice, "_save_edge_tts", _fake_edge)

    res = voice.synthesize("Good morning, traders.")
    assert res["ok"] is True
    assert res["format"] == "mp3"
    assert res["path"] == str(mp3)
    assert res["duration_est"] > 0


def test_briefing_audio_no_brief(monkeypatch):
    monkeypatch.setattr(voice, "_latest_brief", lambda: None)
    res = voice.briefing_audio()
    assert res["ok"] is False
    assert res["note"] == "No brief available"
    assert res["text"] is None
    for key in ("ok", "audio_path", "format", "brief_date", "brief_source",
                "note", "text_preview", "text"):
        assert key in res


def test_briefing_audio_expected_keys(monkeypatch, fake_brief):
    from datetime import datetime, timezone

    voice._audio_cache.clear()
    monkeypatch.setattr(voice, "_latest_brief", lambda: fake_brief)
    monkeypatch.setattr(voice, "synthesize", lambda text: {
        "ok": True, "path": "/tmp/briefing.mp3", "format": "mp3",
        "duration_est": 30, "note": "edge-tts",
    })
    res = voice.briefing_audio()
    assert res["ok"] is True
    assert res["format"] == "mp3"
    assert res["audio_path"] == "/tmp/briefing.mp3"
    # expected date computed with the same UTC rule the code uses (D17) — no
    # local-time flake on hosts east of UTC+2
    assert res["brief_date"] == datetime.fromtimestamp(1_700_000_000.0, tz=timezone.utc).strftime("%Y-%m-%d")
    assert res["brief_source"] == "Morning Brief — 2026-08-17"
    assert res["text_preview"].startswith("# Morning Brief")


# ---------------------------------------------------------------------------
# D4: atomic synthesis — truncated outputs are never served, stale files are
# unlinked before synthesis, and the SAPI WAV fallback is not shadowed.
# ---------------------------------------------------------------------------


def test_synthesize_rejects_truncated_edge_tts_output(monkeypatch, tmp_path):
    """A partially-written MP3 from an interrupted edge-tts write must not be
    served and must not shadow a good WAV from the SAPI fallback."""
    monkeypatch.setattr(voice, "AUDIO_DIR", tmp_path)
    mp3 = tmp_path / "briefing.mp3"
    wav = tmp_path / "briefing.wav"
    monkeypatch.setattr(voice, "AUDIO_FILE", mp3)
    monkeypatch.setattr(voice, "WAV_FILE", wav)

    def _truncated_edge(text, voice_, path):
        Path(path).write_bytes(b"")  # interrupted write -> empty temp file

    def _ok_sapi(text, path):
        Path(path).write_bytes(b"WAVDATA")

    monkeypatch.setattr(voice, "_save_edge_tts", _truncated_edge)
    monkeypatch.setattr(voice, "_save_sapi", _ok_sapi)

    res = voice.synthesize("hello")
    assert res["ok"] is True
    assert res["format"] == "wav"
    assert res["path"] == str(wav)
    # the truncated MP3 was never left at the final path, nor does it shadow WAV
    assert not mp3.exists()
    assert wav.exists() and wav.stat().st_size > 0
    assert voice.audio_file_path() == wav


def test_synthesize_unlinks_stale_outputs_on_failure(monkeypatch, tmp_path):
    """When both backends fail, yesterday's audio must not be served as fresh."""
    monkeypatch.setattr(voice, "AUDIO_DIR", tmp_path)
    mp3 = tmp_path / "briefing.mp3"
    wav = tmp_path / "briefing.wav"
    mp3.write_bytes(b"OLD")
    wav.write_bytes(b"OLD")
    monkeypatch.setattr(voice, "AUDIO_FILE", mp3)
    monkeypatch.setattr(voice, "WAV_FILE", wav)

    def _fail_edge(text, voice_, path):
        raise RuntimeError("no edge_tts")

    def _fail_sapi(text, path):
        raise RuntimeError("no SAPI")

    monkeypatch.setattr(voice, "_save_edge_tts", _fail_edge)
    monkeypatch.setattr(voice, "_save_sapi", _fail_sapi)

    res = voice.synthesize("hi")
    assert res["ok"] is False
    assert not mp3.exists()
    assert not wav.exists()
    assert voice.audio_file_path() is None


# ---------------------------------------------------------------------------
# D5: briefing audio is cached per brief — plain calls don't re-synthesize.
# ---------------------------------------------------------------------------


def test_briefing_audio_caches_until_brief_changes(monkeypatch, fake_brief, tmp_path):
    monkeypatch.setattr(voice, "AUDIO_DIR", tmp_path)
    mp3 = tmp_path / "briefing.mp3"
    monkeypatch.setattr(voice, "AUDIO_FILE", mp3)
    monkeypatch.setattr(voice, "_latest_brief", lambda: fake_brief)
    voice._audio_cache.clear()

    calls = {"n": 0}

    def _counting_synth(text):
        calls["n"] += 1
        mp3.write_bytes(b"MP3DATA")
        return {"ok": True, "path": str(mp3), "format": "mp3",
                "duration_est": 30, "note": "edge-tts"}

    monkeypatch.setattr(voice, "synthesize", _counting_synth)

    r1 = voice.briefing_audio()
    assert r1["ok"] is True
    assert calls["n"] == 1  # synthesized on first call

    r2 = voice.briefing_audio()
    assert r2["ok"] is True
    assert r2["audio_path"] == str(mp3)
    assert calls["n"] == 1  # served from cache — no re-synthesis

    r3 = voice.briefing_audio(force=True)
    assert r3["ok"] is True
    assert calls["n"] == 2  # refresh re-synthesizes


def test_briefing_audio_cache_invalidated_when_brief_changes(monkeypatch, tmp_path):
    monkeypatch.setattr(voice, "AUDIO_DIR", tmp_path)
    mp3 = tmp_path / "briefing.mp3"
    monkeypatch.setattr(voice, "AUDIO_FILE", mp3)
    voice._audio_cache.clear()

    brief = {"id": "abc", "created_at": 1_700_000_000.0, "brief": {"title": "M"},
             "report": "report v1"}
    monkeypatch.setattr(voice, "_latest_brief", lambda: brief)
    calls = {"n": 0}

    def _counting_synth(text):
        calls["n"] += 1
        mp3.write_bytes(b"MP3DATA")
        return {"ok": True, "path": str(mp3), "format": "mp3",
                "duration_est": 10, "note": "edge-tts"}

    monkeypatch.setattr(voice, "synthesize", _counting_synth)
    assert voice.briefing_audio()["ok"] is True
    assert calls["n"] == 1
    # the report changed -> the cache key changes -> re-synthesis
    brief["report"] = "report v2"
    assert voice.briefing_audio()["ok"] is True
    assert calls["n"] == 2


# ---------------------------------------------------------------------------
# agent/config.py robustness (D1/D6/D19/D20). The natural config test module
# is outside the allowed edit list for this task, so coverage lives here.
# ---------------------------------------------------------------------------


def test_detect_context_window_caches_value_not_expiry(monkeypatch):
    """The cache must store the detected window (not the expiry timestamp), so
    a second call returns the same int and the runner computes a sane char
    budget instead of ~2.4 billion."""
    from app.agent import config as config_mod

    monkeypatch.setattr(config_mod, "_context_cache", {})
    calls = {"n": 0}

    class _Resp:
        status_code = 200

        def json(self):
            return {"data": [{"id": "m1", "context_length": 32768}]}

    def _fake_get(url, timeout=4.0, headers=None):
        calls["n"] += 1
        return _Resp()

    monkeypatch.setattr(http_client, "get", _fake_get)

    v1 = config_mod.detect_context_window("http://x", "m1")
    v2 = config_mod.detect_context_window("http://x", "m1")
    assert v1 == 32768
    assert v2 == 32768
    assert calls["n"] == 1  # second call served from cache

    # failures are cached briefly but return None (never the expiry timestamp)
    monkeypatch.setattr(config_mod, "_context_cache", {})

    def _fail_get(url, timeout=4.0, headers=None):
        raise RuntimeError("down")

    monkeypatch.setattr(http_client, "get", _fail_get)
    assert config_mod.detect_context_window("http://y", "m2") is None


def test_detect_context_window_coerces_numeric_strings(monkeypatch):
    """context_length reported as a numeric string is coerced, not rejected."""
    from app.agent import config as config_mod

    monkeypatch.setattr(config_mod, "_context_cache", {})

    class _Resp:
        status_code = 200

        def json(self):
            return {"data": [{"id": "m1", "context_length": "8192", "context_window": 4096}]}

    monkeypatch.setattr(http_client, "get",
                        lambda url, timeout=4.0, headers=None: _Resp())
    assert config_mod.detect_context_window("http://x", "m1") == 8192


def test_config_update_coerces_junk_temperature_and_rounds(tmp_path):
    from app.agent.config import AgentConfig

    cfg = AgentConfig(path=tmp_path / "agent.json")
    # junk input must not raise (bare float()/int() did -> 500) — fall back
    cfg.update({"provider": "mock", "temperature": "not-a-number", "max_rounds": "junk"})
    assert cfg.temperature() == pytest.approx(0.5)
    assert cfg.max_rounds() == 16
    # numeric strings still coerce correctly
    cfg.update({"provider": "mock", "temperature": "0.7", "max_rounds": "12"})
    assert cfg.temperature() == pytest.approx(0.7)
    assert cfg.max_rounds() == 12


def test_config_update_clears_api_key_and_backs_up(tmp_path, monkeypatch):
    from app.agent.config import AgentConfig

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    path = tmp_path / "agent.json"
    cfg = AgentConfig(path=path)
    cfg.update({"provider": "openai", "api_key": "secret-123"})
    assert cfg.api_key() == "secret-123"
    # explicit "" clears a stored key instead of silently keeping it (D19)
    cfg.update({"provider": "openai", "api_key": ""})
    assert cfg.api_key() == ""
    # the pre-write config is preserved as a .bak so a corrupt rewrite can't
    # destroy the last good copy
    assert (tmp_path / "agent.json.bak").exists()


def test_providers_includes_unsloth_and_custom():
    """Unsloth Studio and a generic custom OpenAI-compatible provider are
    registered as local OpenAI-compatible presets."""
    from app.agent import config as config_mod

    assert "unsloth" in config_mod.PROVIDERS
    assert "custom" in config_mod.PROVIDERS
    assert config_mod.PROVIDERS["unsloth"]["base_url"] == "http://127.0.0.1:8888/v1"
    assert config_mod.PROVIDERS["unsloth"]["model"] == "qwen3.8-27b"
    assert config_mod.PROVIDERS["custom"]["base_url"] == ""
    assert config_mod.PROVIDERS["custom"]["model"] == "local-model"
    assert config_mod.PROVIDERS["custom"].get("key_optional") is True


def test_local_openai_providers_includes_unsloth_and_custom():
    from app.agent import config as config_mod

    assert "unsloth" in config_mod.LOCAL_OPENAI_PROVIDERS
    assert "custom" in config_mod.LOCAL_OPENAI_PROVIDERS


def test_custom_provider_returns_stored_api_key_but_lmstudio_does_not(tmp_path):
    from app.agent.config import AgentConfig

    custom = AgentConfig(path=tmp_path / "custom.json")
    custom.update({"provider": "custom", "api_key": "my-custom-key"})
    assert custom.api_key() == "my-custom-key"

    lm = AgentConfig(path=tmp_path / "lm.json")
    lm.update({"provider": "lmstudio", "api_key": "stale-leftover"})
    assert lm.api_key() == ""