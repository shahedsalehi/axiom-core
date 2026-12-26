"""Accounts + session state for multi-user API auth.

Users and sessions live in SQLite (the ``users`` / ``sessions`` tables owned by
:mod:`app.core.db`) — the same store as everything else in the app, so there is
one persistence story rather than a JSON file sitting beside a database.

    - :class:`UserStore` — a thin facade over ``db.py``'s user helpers. Passwords
      are scrypt storage strings from :mod:`app.core.auth`; the plaintext never
      touches disk. Roles are ``admin`` / ``member`` (the v1 role name ``owner``
      still counts as an admin, so an older database keeps working).
    - :class:`SessionStore` — server-side sessions keyed by token *hash*, so only
      sha256 hashes are stored and a process dump yields nothing usable. Unlike
      the earlier in-memory version these survive a restart, which matters now
      that several people stay logged in.
    - :func:`verify_login` — constant-ish time against unknown users by verifying
      against a lazily-minted dummy hash, so "unknown user" and "wrong password"
      cost the same scrypt work.
    - Module singletons :data:`USERS` / :data:`SESSIONS` wired into the app.

``USERS.path`` is kept as the injection seam the tests already use: it names the
legacy JSON location, and the database is derived from its parent, so redirecting
``path`` redirects storage. ``conftest`` additionally pins ``AXIOM_DATABASE_URL``,
which covers every caller that resolves the default database.

Auth is ON unless ``AXIOM_AUTH_ENABLED`` is explicitly falsy; TTL comes from
``AXIOM_SESSION_TTL_MIN`` (default 720 minutes) read fresh per request via
:func:`app.core.config.load_settings`, so ops can rotate without a restart. No
framework imports live here.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path

from app.core import db
from app.core.auth import hash_password, verify_password
from app.core.config import load_settings

# Cookie name shared by login/logout routes and the enforcement middleware.
COOKIE_NAME = "axiom_session"

# The JSON location v1 used. Kept because it is the seam tests and the CLI
# redirect storage through; nothing writes a users.json any more.
BACKEND_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_USERS_PATH = BACKEND_ROOT / "data" / "users.json"

# Roles. 'owner' is the v1 name and is treated as an admin (see db.ADMIN_ROLES).
ROLE_ADMIN = "admin"
ROLE_MEMBER = "member"
VALID_ROLES = (ROLE_ADMIN, ROLE_MEMBER)

# Minimum password length for a new account or a change.
MIN_PASSWORD_LENGTH = 8

# Owner buckets for per-user memory partitioning (P1-4). A row's owner bucket is
# stored in the ``owner_user`` column, which predates this feature: it was added on
# every user-facing table during the multi-user work precisely so isolation could
# be switched on later as a code change rather than a migration, and it is '' in
# every existing row.
#
#: Owner bucket for records that predate partitioning (and for every existing row).
LEGACY_OWNER = "legacy"

#: Owner bucket for records explicitly shared with every user.
GLOBAL_OWNER = "global"


def _db_target(path: Path | str | None, db_path: Path | str | None) -> Path | None:
    """Which database a store should use.

    ``db_path`` wins; otherwise an injected ``path`` (the legacy JSON location)
    maps to a database beside it; otherwise ``None`` = the application database.
    """
    if db_path is not None:
        return Path(db_path)
    if path is not None:
        return Path(path).parent / "axiom.db"
    return None


def is_admin(user: dict | None) -> bool:
    """True when ``user`` holds an admin role (the v1 ``owner`` included)."""
    return bool(user) and str(user.get("role") or "").lower() in db.ADMIN_ROLES


def normalize_owner(owner: object) -> str:
    """Normalise an owner bucket: lowercased/stripped, empty -> ``"legacy"``.

    ``owner_user`` is ``''`` in every row written before partitioning, so the
    empty string has to mean "legacy heritage" rather than "nobody".
    """
    return str(owner or "").strip().lower() or LEGACY_OWNER


def owner_visible(item_owner: object, scope: object) -> bool:
    """The list-scope predicate shared by the memory stores (P1-4).

    - ``scope`` falsy/``None``/``"*"`` -> every item (the endpoint default and
      admin/maintenance sweeps; keeps ``AXIOM_AUTH_ENABLED=0`` reads unchanged).
    - ``scope == "global"`` -> only ``global`` items.
    - any other name (e.g. ``"alice"``) -> ``{alice, global, legacy}``
      (own + shared + pre-partition heritage).

    The SQL form of this predicate lives in the stores so list() can filter on the
    ``owner_user`` column instead of reading each row's document; the two must
    agree. ``tests/test_owner_partition.py`` pins them against each other.
    """
    if scope is None:
        return True
    s = str(scope).strip().lower()
    if not s or s == "*":
        return True
    item = normalize_owner(item_owner)
    if s == GLOBAL_OWNER:
        return item == GLOBAL_OWNER
    return item in (s, GLOBAL_OWNER, LEGACY_OWNER)


def owner_where(scope: object, column: str = "owner_user") -> tuple[str, dict[str, str]]:
    """The SQL twin of :func:`owner_visible`, for a store's ``list()``.

    Returns ``("", {})`` when the scope is unfiltered, else a predicate plus its
    bound parameters. Filtering on the column means a scoped listing reads no
    document at all, which is the property the stores were built around.

    The stored value is normalised in SQL exactly as :func:`normalize_owner` does
    it in Python — ``owner_user`` is ``''`` in every row written before
    partitioning, and that has to land in the ``legacy`` bucket rather than in
    "nobody". ``column`` is only ever a literal from the calling store, never
    caller input; the scope itself is always a bound parameter.
    """
    if scope is None:
        return "", {}
    s = str(scope).strip().lower()
    if not s or s == "*":
        return "", {}
    norm = f"LOWER(TRIM(COALESCE({column}, '')))"
    if s == GLOBAL_OWNER:
        return f"{norm} = '{GLOBAL_OWNER}'", {}
    return (
        f"{norm} IN (:owner_scope, '{GLOBAL_OWNER}', '{LEGACY_OWNER}', '')",
        {"owner_scope": s},
    )


def can_manage(bucket: object, actor: object, is_admin: bool = False) -> bool:
    """True when ``actor`` may delete or promote a record in ``bucket`` (P1-4).

    The policy is same-bucket-or-admin. An admin is passed in as a bool rather than
    inferred here, because establishing it needs the user ROW (``is_admin(user)``)
    and that lookup belongs at the call site, not in a pure policy helper.

    Note this is deliberately strict about the shared buckets: a member cannot
    delete or promote ``global``/``legacy`` records, only their own. Those are
    everyone's data, so removing or re-scoping them is an admin action. With auth
    off the callers skip this entirely, which is what keeps single-user deploys
    unchanged.
    """
    if not str(actor or "").strip():
        return False
    if is_admin:
        return True
    return normalize_owner(actor) == normalize_owner(bucket)


def current_owner(request: object) -> str | None:
    """The calling user's memory-partition bucket, or ``None`` when anonymous.

    Resolves the session cookie (or a ``Authorization: Bearer`` token) to a
    username, lowercased. ``None`` means auth is off or the caller is anonymous;
    callers map that to ``"legacy"`` for writes and to ``"*"``/``None`` for reads.

    Duck-typed on ``request`` (only ``.cookies.get`` and ``.headers.get`` are
    touched) so this module keeps its no-framework-imports invariant.
    """
    try:
        if not auth_enabled():
            return None
    except Exception:  # noqa: BLE001 - a config hiccup must read as "auth off"
        return None
    raw = ""
    try:
        raw = (request.cookies.get(COOKIE_NAME) or "").strip()
    except Exception:  # noqa: BLE001
        raw = ""
    username: str | None = SESSIONS.validate(raw) if raw else None
    if not username:
        try:
            authz = request.headers.get("authorization", "") or ""
        except Exception:  # noqa: BLE001
            authz = ""
        if authz[:7].lower() == "bearer ":
            bearer = authz[7:].strip()
            try:
                from .pat import PAT_PREFIX, validate_pat

                if bearer.startswith(PAT_PREFIX):
                    pat_user = validate_pat(bearer)
                    username = pat_user["username"] if pat_user else None
                else:
                    username = SESSIONS.validate(bearer)
            except Exception:  # noqa: BLE001
                username = None
    if not username:
        return None
    return str(username).strip().lower() or None


class UserStore:
    """SQLite-backed users; the schema is owned by :mod:`app.core.db`."""

    def __init__(
        self, path: Path | str | None = None, *, db_path: Path | str | None = None
    ) -> None:
        self.path = Path(path) if path is not None else None
        self.db_path = Path(db_path) if db_path is not None else None

    # -- internals -----------------------------------------------------------

    def _target(self) -> Path | None:
        """Resolved at call time: tests rebind ``path`` after construction."""
        return _db_target(self.path, self.db_path)

    # -- reads ---------------------------------------------------------------

    def exists(self, username: str) -> bool:
        return db.get_user_by_username(username, path=self._target()) is not None

    def get(self, username: str) -> dict | None:
        """The full user row (never includes a usable plaintext password)."""
        return db.get_user_by_username(username, path=self._target())

    def get_by_id(self, user_id: str) -> dict | None:
        return db.get_user(user_id, path=self._target())

    def list(self) -> list[dict]:
        return db.list_users(path=self._target())

    def count(self) -> int:
        return len(self.list())

    def count_admins(self) -> int:
        return db.count_admins(path=self._target())

    def get_record(self, username: str) -> dict | None:
        """Legacy shape (``hash``/``created``) kept for older callers."""
        user = self.get(username)
        if user is None:
            return None
        return {
            "id": user["id"],
            "username": user["username"],
            "hash": user["password_hash"],
            "created": user["created_at"],
            "display_name": user["display_name"],
            "role": user["role"],
            "disabled": int(user["disabled"] or 0),
            "must_change_password": int(user["must_change_password"] or 0),
        }

    # -- writes --------------------------------------------------------------

    def create(
        self,
        username: str,
        password: str,
        *,
        role: str = ROLE_MEMBER,
        display_name: str = "",
        must_change: bool = False,
    ) -> bool:
        """Add a user; False when the username is taken (never overwrites)."""
        name = (username or "").strip()
        if not name or not password:
            return False
        if self.exists(name):
            return False
        try:
            user = db.create_user(
                "",
                hash_password(password),
                display_name=display_name or "",
                role=role if role in VALID_ROLES else ROLE_MEMBER,
                username=name,
                path=self._target(),
            )
        except ValueError:
            # Lost a race with a concurrent creator; the name is taken either way.
            return False
        if must_change:
            db.update_user(
                user["id"], must_change_password=True, path=self._target()
            )
        return True

    def set_password(
        self,
        username: str,
        password: str,
        *,
        must_change: bool = False,
        keep_session_token: str | None = None,
        revoke_all: bool = False,
    ) -> bool:
        """Replace a password and revoke stale sessions."""
        user = self.get(username)
        if user is None or not password:
            return False
        updated = db.update_user(
            user["id"],
            password_hash=hash_password(password),
            must_change_password=must_change,
            path=self._target(),
        )
        if updated is None:
            return False
        if revoke_all:
            db.revoke_all_for_user(user["id"], path=self._target())
        elif keep_session_token:
            db.revoke_other_sessions(
                user["id"], keep_session_token, path=self._target()
            )
        return True

    def set_disabled(self, username: str, disabled: bool) -> bool:
        user = self.get(username)
        if user is None:
            return False
        if disabled:
            # Disabling must take effect now, not at the next login.
            db.revoke_all_for_user(user["id"], path=self._target())
        return (
            db.update_user(user["id"], disabled=disabled, path=self._target()) is not None
        )

    def set_role(self, username: str, role: str) -> bool:
        if role not in VALID_ROLES:
            return False
        user = self.get(username)
        if user is None:
            return False
        return db.update_user(user["id"], role=role, path=self._target()) is not None

    def set_display_name(self, username: str, display_name: str) -> bool:
        user = self.get(username)
        if user is None:
            return False
        return (
            db.update_user(user["id"], display_name=display_name, path=self._target())
            is not None
        )

    def delete(self, username: str) -> bool:
        user = self.get(username)
        if user is None:
            return False
        return db.delete_user(user["id"], path=self._target())

    def note_login(self, username: str) -> None:
        user = self.get(username)
        if user is not None:
            db.update_user(user["id"], touch_login=True, path=self._target())

    # -- verification --------------------------------------------------------

    def verify(self, username: str, password: str) -> dict | None:
        """The user row when the password is right, else None.

        Always runs exactly one scrypt verification (against a dummy hash when the
        user does not exist), so response timing does not reveal whether a
        username exists. Unknown and disabled accounts fail closed.
        """
        user = db.get_user_by_username(username or "", path=self._target())
        stored = user["password_hash"] if user else _get_dummy_hash()
        ok = verify_password(password, stored)
        if not user or not ok or int(user.get("disabled") or 0):
            return None
        return user


# Lazily-minted stand-in hash so unknown-user logins still burn one scrypt run
# (constant-ish time between "no such user" and "wrong password"). Computed on
# first failed lookup, then cached — import time stays fast.
_dummy_hash: str | None = None
_dummy_lock = threading.Lock()


def _get_dummy_hash() -> str:
    global _dummy_hash
    if _dummy_hash is None:
        with _dummy_lock:
            if _dummy_hash is None:
                _dummy_hash = hash_password("axiom-dummy-verify-password")
    return _dummy_hash


def verify_login(username: str, password: str, *, store: UserStore | None = None) -> bool:
    """Check credentials; True only for an enabled account with the right password."""
    st = store if store is not None else USERS
    return st.verify(username, password) is not None


class SessionStore:
    """Server-side sessions in SQLite, keyed by token hash (never the raw token).

    ``now`` is a seam for tests (monkeypatch ``_now`` to travel in time): expiry is
    therefore compared in Python rather than with SQL date functions.
    """

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        db_path: Path | str | None = None,
        now: Callable[[], float] | None = None,
    ) -> None:
        self.path = Path(path) if path is not None else None
        self.db_path = Path(db_path) if db_path is not None else None
        self._now = now if now is not None else time.time

    def _target(self) -> Path | None:
        return _db_target(self.path, self.db_path)

    def create(self, username: str, ttl_seconds: float) -> str:
        """Mint a session for ``username``; returns the RAW client-facing token."""
        user = db.get_user_by_username(username, path=self._target())
        if user is None:
            raise ValueError(f"no such user: {username}")
        return db.create_session(
            user["id"], max(0.0, float(ttl_seconds)), now=self._now(), path=self._target()
        )

    def validate_user(self, raw_token: str) -> dict | None:
        """The session's user row, or None when missing/expired/disabled."""
        if not raw_token:
            return None
        return db.validate_session(raw_token, now=self._now(), path=self._target())

    def validate(self, raw_token: str) -> str | None:
        """Resolve a raw token to its username; None when missing/expired."""
        user = self.validate_user(raw_token)
        return str(user["username"]) if user else None

    def revoke(self, raw_token: str) -> bool:
        """Delete a session by raw token; True when it existed."""
        if not raw_token:
            return False
        return db.revoke_session(raw_token, path=self._target())

    def revoke_user(self, username: str) -> int:
        """Drop every session belonging to a user; returns how many were removed."""
        user = db.get_user_by_username(username, path=self._target())
        if user is None:
            return 0
        return db.revoke_all_for_user(user["id"], path=self._target())

    def clear(self) -> None:
        """Drop every session (test isolation / logout-everywhere)."""
        with db.connect_ready(self._target()) as conn:
            conn.execute("DELETE FROM sessions")

    def purge_expired(self) -> int:
        return db.purge_expired_sessions(now=self._now(), path=self._target())

    def __len__(self) -> int:
        with db.connect_ready(self._target()) as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM sessions").fetchone()
        return int(row["n"])


def session_ttl_seconds() -> float:
    """TTL in seconds, read FRESH from env each call (tests rotate TTL live)."""
    return load_settings().session_ttl_min * 60


def auth_enabled() -> bool:
    """Auth toggle, read FRESH from env each call (ops can flip without restart)."""
    return load_settings().auth_enabled


# App-wide singletons (routes + middleware share these exact instances).
USERS = UserStore()
SESSIONS = SessionStore()

__all__ = [
    "COOKIE_NAME",
    "DEFAULT_USERS_PATH",
    "GLOBAL_OWNER",
    "LEGACY_OWNER",
    "MIN_PASSWORD_LENGTH",
    "ROLE_ADMIN",
    "ROLE_MEMBER",
    "SESSIONS",
    "USERS",
    "VALID_ROLES",
    "SessionStore",
    "UserStore",
    "auth_enabled",
    "can_manage",
    "current_owner",
    "is_admin",
    "normalize_owner",
    "owner_visible",
    "owner_where",
    "session_ttl_seconds",
    "verify_login",
]
