"""Voice briefing: optional TTS export for the latest morning/weekly brief.

TTS backends, in order:

1. edge-tts (optional Python package) -> MP3
2. Windows SAPI via PowerShell (System.Speech, win32 only) -> WAV
3. Fallback: return the brief text with a note (Linux/Docker without edge-tts).

Every public function never raises and never returns a non-JSON-safe value.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import os
import subprocess
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .agent.store import SessionStore

log = logging.getLogger("axiom.voice")

AUDIO_DIR = Path(__file__).resolve().parent.parent / "data" / "voice"
AUDIO_FILE = AUDIO_DIR / "briefing.mp3"
WAV_FILE = AUDIO_DIR / "briefing.wav"

DEFAULT_TTS_VOICE = "en-US-GuyNeural"

# Session kinds that count as a "brief" (morning daily + weekly).
BRIEF_KINDS = ("morning", "weekly")

# ~150 words per minute for a natural reading pace.
WORDS_PER_SECOND = 2.5

# Serialize synthesis + refresh so concurrent requests can't interleave writes
# to the same final audio file (D4).
_synth_lock = threading.Lock()

# Cache of the last synthesized payload, keyed by brief id + content stamp, so
# plain GETs serve the stored file without re-running TTS on every poll (D5).
_audio_cache: dict[str, dict[str, Any]] = {}


def _latest_brief() -> dict | None:
    """Full session document of the most recent morning/weekly brief with a
    non-empty report, or None when no such brief exists (never raises)."""
    store = SessionStore()
    for summary in store.list():  # newest first (by file mtime)
        kind = str(summary.get("kind") or "")
        title = str(summary.get("title") or "").lower()
        if kind not in BRIEF_KINDS and "morning brief" not in title and "weekly brief" not in title:
            continue
        session = store.get(str(summary.get("id") or ""))
        if session and (session.get("report") or "").strip():
            return session
    return None


def latest_brief_text() -> str | None:
    """Most recent morning brief's rendered text, or None when none exists."""
    session = _latest_brief()
    if session is None:
        return None
    return session.get("report") or None


def _brief_date(session: dict) -> str | None:
    ts = session.get("created_at") or session.get("updated_at")
    if not ts:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return None


def _brief_source(session: dict) -> str:
    brief = session.get("brief") or {}
    title = str(brief.get("title") or "").strip()
    return title or "Morning brief"


def _duration_est(text: str) -> int:
    """Rough spoken duration in seconds (~150 wpm)."""
    words = max(1, len((text or "").split()))
    return round(words / WORDS_PER_SECOND)


def _unlink(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def audio_file_path() -> Path | None:
    """Path to the currently stored briefing audio file, or None.

    Synthesis writes are atomic (temp file + rename), so a file present here
    with size > 0 is always a complete output — a truncated MP3 from an
    interrupted edge-tts write can never shadow the SAPI WAV fallback (D4).
    """
    for path in (AUDIO_FILE, WAV_FILE):
        if path.exists() and path.stat().st_size > 0:
            return path
    return None


def _run_async(coro):
    """Run a coroutine to completion without clobbering a running event loop.

    ``asyncio.run`` raises RuntimeError when called from a thread that already
    has a running loop (e.g. an async route handler), so in that case the
    coroutine runs to completion on a dedicated loop in a short-lived daemon
    thread instead (D9). Exceptions are re-raised in the caller.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(coro)
        return

    error: list[BaseException | None] = [None]

    def _runner():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(coro)
        except BaseException as exc:  # noqa: BLE001
            error[0] = exc
        finally:
            loop.close()

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    thread.join()
    if error[0] is not None:
        raise error[0]


def _save_edge_tts(text: str, voice: str, path: Path) -> None:
    """Synthesize with edge-tts. ``Communicate.save`` is a coroutine in recent
    versions; older releases return synchronously — handle both."""
    import edge_tts

    comm = edge_tts.Communicate(text, voice)
    result = comm.save(str(path))
    if inspect.isawaitable(result):
        _run_async(result)


def _write_text_temp(text: str) -> Path:
    """Private temp file for SAPI's stdin payload: unique path, 0o600 perms —
    never tempfile.mktemp's predictable/TOCTOU-able name (D8)."""
    fd, name = tempfile.mkstemp(prefix="axiom_tts_", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            os.chmod(name, 0o600)
        except OSError:
            pass
    except BaseException:
        try:
            Path(name).unlink()
        except OSError:
            pass
        raise
    return Path(name)


def _save_sapi(text: str, path: Path) -> None:
    """Synthesize with Windows SAPI (System.Speech) via PowerShell -> WAV.
    The text is read from a temp file so long briefs fit on the command line."""
    script = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "$s.SetOutputToWaveFile('{0}'); "
        "$t = Get-Content -Raw -Encoding UTF8 -LiteralPath '{1}'; "
        "$s.Speak($t); $s.Dispose()"
    )
    tmp = _write_text_temp(text)
    try:
        cmd = [
            "powershell", "-NoProfile", "-NonInteractive", "-Command",
            script.format(str(path).replace("'", "''"), str(tmp).replace("'", "''")),
        ]
        subprocess.run(cmd, check=True, capture_output=True, timeout=180)
        if not path.exists() or path.stat().st_size == 0:
            raise RuntimeError("SAPI produced no audio output.")
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _new_audio_temp(suffix: str) -> Path:
    """Private temp file under AUDIO_DIR for an in-progress synthesis. The
    finished file is renamed over the final path with os.replace, so a crash
    mid-write never leaves a truncated briefing.mp3 at the served path (D4)."""
    fd, name = tempfile.mkstemp(prefix="axiom_tts_", suffix=suffix, dir=str(AUDIO_DIR))
    os.close(fd)
    try:
        os.chmod(name, 0o600)
    except OSError:
        pass
    return Path(name)


def synthesize(text: str, voice: str = DEFAULT_TTS_VOICE) -> dict[str, Any]:
    """Synthesize ``text`` to an audio file. Returns {ok, path, format,
    duration_est, note}. Never raises — on total failure returns ok=False with
    a note explaining what was tried."""
    text = (text or "").strip()
    if not text:
        return {"ok": False, "path": None, "format": None, "duration_est": 0,
                "note": "Nothing to read aloud."}
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)

    with _synth_lock:
        # stale outputs from an earlier brief must never be served as fresh:
        # drop them before synthesis so a failed run yields "no audio" rather
        # than replaying yesterday's file (D4).
        _unlink(AUDIO_FILE)
        _unlink(WAV_FILE)

        # 1) edge-tts -> MP3 (preferred: compact, fast)
        try:
            tmp = _new_audio_temp(".mp3")
            try:
                _save_edge_tts(text, voice, tmp)
                if tmp.exists() and tmp.stat().st_size > 0:
                    os.replace(tmp, AUDIO_FILE)
                    return {"ok": True, "path": str(AUDIO_FILE), "format": "mp3",
                            "duration_est": _duration_est(text), "note": "edge-tts"}
            finally:
                _unlink(tmp)
        except Exception as exc:  # noqa: BLE001
            log.warning("voice: edge-tts unavailable/failed (%s)", exc)

        # 2) Windows SAPI -> WAV
        try:
            tmp = _new_audio_temp(".wav")
            try:
                _save_sapi(text, tmp)
                if tmp.exists() and tmp.stat().st_size > 0:
                    os.replace(tmp, WAV_FILE)
                    return {"ok": True, "path": str(WAV_FILE), "format": "wav",
                            "duration_est": _duration_est(text), "note": "Windows SAPI (PowerShell)"}
            finally:
                _unlink(tmp)
        except Exception as exc:  # noqa: BLE001
            log.warning("voice: SAPI synthesis failed (%s)", exc)

        return {"ok": False, "path": None, "format": None, "duration_est": _duration_est(text),
                "note": "TTS unavailable (edge-tts and Windows SAPI both failed)."}


def _brief_key(session: dict) -> str:
    """Cache stamp for one brief: id + mtime + report-content hash, so any
    edit to the report invalidates the audio cache and re-synthesizes (D5)."""
    report = (session.get("report") or "").strip()
    stamp = hashlib.sha1(report.encode("utf-8", errors="replace")).hexdigest()[:12]
    updated = session.get("updated_at") or session.get("created_at")
    return f"{session.get('id')}|{updated}|{stamp}"


def briefing_audio(force: bool = False) -> dict[str, Any]:
    """Orchestrate the voice briefing: latest brief -> audio.

    Audio is cached: a plain call returns the stored file whenever the
    underlying brief hasn't changed (no re-synthesis — the plain GET dashboard
    poll never blocks on the 180s SAPI subprocess). Pass force=True (the
    /refresh endpoint) to re-synthesize. Returns {ok, audio_path, format,
    brief_date, brief_source, note, text_preview, text}. Never raises."""
    session = _latest_brief()
    if session is None:
        return {"ok": False, "audio_path": None, "format": None,
                "brief_date": None, "brief_source": None,
                "note": "No brief available", "text_preview": None, "text": None}

    report = (session.get("report") or "").strip()
    common = {
        "brief_date": _brief_date(session),
        "brief_source": _brief_source(session),
        "text_preview": report[:300],
        "text": report,
    }
    if not force:
        cached = _audio_cache.get(_brief_key(session))
        stored = audio_file_path()
        if cached and stored is not None:
            return {"ok": True, "audio_path": str(stored),
                    "format": cached["format"], "note": cached["note"], **common}

    res = synthesize(report)
    if not res["ok"]:
        return {"ok": False, "audio_path": None, "format": None,
                "note": res["note"], **common}
    payload = {"ok": True, "audio_path": res["path"], "format": res["format"],
               "note": res["note"], **common}
    _audio_cache[_brief_key(session)] = payload
    return payload