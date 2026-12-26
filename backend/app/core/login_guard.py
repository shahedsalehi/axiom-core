"""Brute-force guard for /api/auth/login (failed-login lockout).

Tracks FAILED login attempts keyed by BOTH the attempted username and the
client IP — two independent counters per attempt, and either one tripping
blocks the request. After ``AXIOM_AUTH_MAX_FAILURES`` failures (default 5)
within ``AXIOM_AUTH_FAILURE_WINDOW_MIN`` minutes (default 15), further
attempts from that identity are rejected for ``AXIOM_AUTH_LOCKOUT_MIN``
minutes (default 15). A successful login clears the identity's counters.

Shape mirrors :class:`app.core.accounts.SessionStore`: in-memory only (state
does not survive a restart; re-login is cheap in a single-owner deployment),
thread-safe via a :class:`threading.Lock`, with an injectable ``now`` clock
seam for tests. Expired entries are pruned opportunistically on every
record/check so the maps cannot grow unbounded.

The guard is active ONLY while auth is enabled (``AXIOM_AUTH_ENABLED``): when
disabled every method is a zero-behavior pass-through (nothing recorded,
never locked) — read fresh per call via :func:`app.core.config.load_settings`
so ops can flip the toggle without a restart. No framework imports live here.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from app.core.config import load_settings

# Key namespaces keep the two identity kinds independent even when the raw
# values collide ("user:1.2.3.4" can never alias "ip:1.2.3.4").
_USER_PREFIX = "user:"
_IP_PREFIX = "ip:"


class LoginGuard:
    """In-memory failed-login tracker with sliding-window lockout."""

    def __init__(self, now: Callable[[], float] | None = None) -> None:
        # key ("user:<name>" / "ip:<ip>") -> failure timestamps inside window
        self._fails: dict[str, list[float]] = {}
        # key -> timestamp after which attempts are allowed again
        self._locked_until: dict[str, float] = {}
        self._lock = threading.Lock()
        self._now = now if now is not None else time.time

    # -- operations ------------------------------------------------------------

    def is_locked(self, username: str, ip: str) -> bool:
        """True when either identity is locked out right now.

        Disabled mode (auth off) is always False, without touching counters.
        """
        st = load_settings()
        if not st.auth_enabled:
            return False
        now = self._now()
        with self._lock:
            self._prune_locked(now, st.auth_failure_window_min * 60.0)
            return any(
                self._locked_until.get(key, 0.0) > now
                for key in self._keys(username, ip)
            )

    def record_failure(self, username: str, ip: str) -> None:
        """Count one failed attempt against both identities.

        When either counter reaches the threshold within the window, that
        identity locks for the lockout duration. No-op when auth is disabled.
        """
        st = load_settings()
        if not st.auth_enabled:
            return
        now = self._now()
        window_s = max(0.0, st.auth_failure_window_min * 60.0)
        lockout_s = max(0.0, st.auth_lockout_min * 60.0)
        with self._lock:
            self._prune_locked(now, window_s)
            for key in self._keys(username, ip):
                cutoff = now - window_s
                events = [t for t in self._fails.get(key, []) if t > cutoff]
                events.append(now)
                self._fails[key] = events
                if len(events) >= st.auth_max_failures:
                    self._locked_until[key] = now + lockout_s

    def reset(self, username: str, ip: str) -> None:
        """Clear both identities' counters (called after a successful login).

        Unconditional on the enabled flag: when auth is off nothing was ever
        recorded, so this is naturally free.
        """
        with self._lock:
            for key in self._keys(username, ip):
                self._fails.pop(key, None)
                self._locked_until.pop(key, None)

    def clear(self) -> None:
        """Drop all state (test isolation)."""
        with self._lock:
            self._fails.clear()
            self._locked_until.clear()

    # -- internals ---------------------------------------------------------------

    @staticmethod
    def _keys(username: str, ip: str) -> tuple[str, str]:
        return (_USER_PREFIX + username, _IP_PREFIX + ip)

    def _prune_locked(self, now: float, window_s: float) -> None:
        """Drop expired lockouts and out-of-window failures (call under lock).

        Runs on every record/check so identities that stop attacking age out
        of memory instead of accumulating forever.
        """
        cutoff = now - max(0.0, window_s)
        expired_fails = [
            key for key, events in self._fails.items() if not any(t > cutoff for t in events)
        ]
        for key in expired_fails:
            del self._fails[key]
        expired_locks = [
            key for key, until in self._locked_until.items() if until <= now
        ]
        for key in expired_locks:
            del self._locked_until[key]

    def __len__(self) -> int:
        """Number of distinct tracked identities (both kinds, test/introspection)."""
        with self._lock:
            return len(set(self._fails) | set(self._locked_until))


# App-wide singleton (the login route shares this exact instance).
LOGIN_GUARD = LoginGuard()

__all__ = ["LOGIN_GUARD", "LoginGuard"]
