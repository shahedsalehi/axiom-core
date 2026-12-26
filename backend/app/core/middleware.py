"""Request-ID propagation + shared 500 payload helpers (ops hardening).

Every response carries an ``X-Request-ID`` header (UUID4). Unhandled
exceptions produce a stable JSON body ``{"ok": false, "detail": "internal
error", "request_id": ...}`` instead of leaking internals; HTTPException
behavior is untouched (FastAPI's own handlers still apply).

Also home of :class:`AuthMiddleware` — the ON-by-default (``AXIOM_AUTH_ENABLED``)
enforcement layer for the API: every ``/api/*`` path requires a
valid session cookie except a small allowlist, while non-API paths stay open
so the SPA can render its own login screen.
"""

from __future__ import annotations

import contextvars
import logging
import uuid

from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from .accounts import COOKIE_NAME, SESSIONS, auth_enabled, is_admin

log = logging.getLogger("axiom.request")

REQUEST_ID_HEADER = "X-Request-ID"

# /api paths reachable without a session cookie while auth is enabled: health
# probes and the auth flow itself. Everything else under /api/ is protected.
AUTH_EXEMPT_PATHS = frozenset(
    {
        "/api/health",
        "/api/auth/me",
        "/api/auth/login",
        # Telegram cannot present a browser session. This route authenticates itself with
        # `X-Telegram-Bot-Api-Secret-Token` plus the configured chat id, and fails closed
        # without both. Exempting it is what lets auth-on instances receive approve taps.
        "/api/notify/telegram/webhook",
    }
)

# The admin area: needs a session AND an admin role.
ADMIN_PREFIX = "/api/admin"

# While a password change is pending, only these remain reachable — enough for the
# SPA to show the "choose a new password" screen and for the user to log out.
PASSWORD_CHANGE_EXEMPT = frozenset(
    {
        "/api/health",
        "/api/auth/me",
        "/api/auth/login",
        "/api/auth/logout",
        "/api/auth/password",
    }
)

_request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "axiom_request_id", default=""
)


def new_request_id() -> str:
    return str(uuid.uuid4())


def current_request_id() -> str:
    """Request id for the current context, or a fresh UUID4 when unset."""
    rid = _request_id_var.get()
    return rid or new_request_id()


def error_payload(request_id: str | None = None) -> dict:
    """Stable, information-lean 500 body."""
    return {"ok": False, "detail": "internal error", "request_id": request_id or current_request_id()}


def error_response(request_id: str | None = None) -> JSONResponse:
    rid = request_id or current_request_id()
    return JSONResponse(
        status_code=500,
        content=error_payload(rid),
        headers={REQUEST_ID_HEADER: rid},
    )


class RequestIdMiddleware(BaseHTTPMiddleware):
    """Stamp every response with X-Request-ID and log+shape unhandled errors.

    The middleware sits outermost so it sees exceptions raised anywhere in the
    user-middleware stack; the app's Exception handler (ServerErrorMiddleware)
    remains as a backstop and reads the same contextvar.
    """

    async def dispatch(self, request, call_next):
        rid = new_request_id()
        token = _request_id_var.set(rid)
        try:
            response = await call_next(request)
        except Exception:
            log.exception(
                "Unhandled error on %s %s", request.method, request.url.path
            )
            return error_response(rid)
        finally:
            _request_id_var.reset(token)
        try:
            response.headers[REQUEST_ID_HEADER] = rid
        except Exception:  # noqa: BLE001 — header stamping must never break a response
            pass
        return response


def unauthorized_response(request_id: str | None = None) -> JSONResponse:
    """Standard JSON envelope for auth rejections (shape mirrors error_payload)."""
    rid = request_id or current_request_id()
    return JSONResponse(
        status_code=401,
        content={"ok": False, "detail": "authentication required", "request_id": rid},
        headers={REQUEST_ID_HEADER: rid},
    )


def forbidden_response(request_id: str | None = None) -> JSONResponse:
    """403 for an authenticated caller who lacks the required role."""
    rid = request_id or current_request_id()
    return JSONResponse(
        status_code=403,
        content={"ok": False, "detail": "administrator access required", "request_id": rid},
        headers={REQUEST_ID_HEADER: rid},
    )


def password_change_required_response(request_id: str | None = None) -> JSONResponse:
    """403 while a password change is pending.

    Carries a ``code`` so the SPA can route straight to the change screen instead
    of pattern-matching on the human-readable detail.
    """
    rid = request_id or current_request_id()
    return JSONResponse(
        status_code=403,
        content={
            "ok": False,
            "detail": "password change required",
            "code": "password_change_required",
            "request_id": rid,
        },
        headers={REQUEST_ID_HEADER: rid},
    )


class AuthMiddleware(BaseHTTPMiddleware):
    """Session enforcement for /api/* (multi-user).

    Registered INNER relative to RequestIdMiddleware so its rejections carry a
    request_id, and inner relative to the CORS layers so browser preflights are
    answered by CORSMiddleware before this runs (preflights never carry cookies;
    blocking them would break credentialed cross-origin frontends).

    Three gates, in order: a valid session, no pending password change, and — for
    ``/api/admin/*`` — an admin role. Non-/api paths always pass so the SPA can
    render its own login screen.
    """

    async def dispatch(self, request, call_next):
        if not auth_enabled():
            return await call_next(request)
        path = request.url.path.rstrip("/") or "/"
        if not path.startswith("/api"):
            return await call_next(request)
        if path in AUTH_EXEMPT_PATHS:
            return await call_next(request)
        # A publication share link or public publishing feed/receipt is meant to be opened externally.
        if request.method == "GET" and path.startswith("/api/shares/") and path.count("/") == 3:
            return await call_next(request)
        raw_token = request.cookies.get(COOKIE_NAME) or ""
        user = SESSIONS.validate_user(raw_token) if raw_token else None
        if user is None:
            authz = (request.headers.get("authorization") or "").strip()
            if authz[:7].lower() == "bearer ":
                bearer = authz[7:].strip()
                from .pat import PAT_PREFIX, validate_pat

                if bearer.startswith(PAT_PREFIX):
                    user = validate_pat(bearer)
        if user is None:
            log.info(
                "auth: rejected %s %s (missing/invalid session)", request.method, request.url.path
            )
            return unauthorized_response()
        if int(user.get("must_change_password") or 0) and path not in PASSWORD_CHANGE_EXEMPT:
            log.info(
                "auth: %s %s blocked pending a password change",
                request.method,
                request.url.path,
            )
            return password_change_required_response()
        if path.startswith(ADMIN_PREFIX) and not is_admin(user):
            log.info(
                "auth: %s %s is not an admin", request.method, request.url.path
            )
            return forbidden_response()
        return await call_next(request)
