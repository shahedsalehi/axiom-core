"""Atomic filesystem primitives for persistent stores (crash-safe writes).

Every persistent store in the app used to save via plain
``Path.write_text(json.dumps(...))``. A crash or power loss mid-write leaves a
truncated file behind and the store silently resets to empty on next load.
These helpers make the write atomic:

    - payload is written to a sibling temp file in the SAME directory
      (same volume → ``os.replace`` is atomic),
    - flushed and ``fsync``-ed so the bytes survive power loss,
    - then renamed over the destination with ``os.replace`` (atomic on both
      POSIX and Windows).

On any failure the temp file is removed and the original destination file is
left untouched.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

# Windows quirk: two processes/threads replacing onto the SAME destination can
# transiently fail with PermissionError (WinError 5) while the previous handle
# is released. A short bounded retry makes racing writers converge; nothing is
# corrupted either way because the rename itself is still atomic.
_REPLACE_ATTEMPTS = 10
_REPLACE_RETRY_SECONDS = 0.01


def _atomic_replace(tmp: str, dest: Path) -> None:
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(tmp, dest)
            return
        except PermissionError:
            if attempt == _REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(_REPLACE_RETRY_SECONDS)


def atomic_write_text(path: Path | str, text: str, *, encoding: str = "utf-8") -> None:
    """Write ``text`` to ``path`` atomically (temp file + fsync + os.replace)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=p.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding=encoding) as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        _atomic_replace(tmp, p)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path | str, obj: Any, *, indent: int | None = None) -> None:
    """Serialize ``obj`` to JSON and write it atomically to ``path``."""
    atomic_write_text(
        path,
        json.dumps(obj, ensure_ascii=False, default=str, indent=indent),
    )


__all__ = ["atomic_write_json", "atomic_write_text"]
