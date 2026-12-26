"""Dynamic FastAPI router proxy for extension plugins (``/api/ext/{slug}/*``).

Instead of mutating FastAPI's static route table at runtime, Core mounts this
single catch-all router once. Enable, disable, and reload take effect
immediately with zero server restart, and Core's ``AuthMiddleware`` protects
every plugin route automatically because the prefix sits under ``/api/*``.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.routing import Match

from app.core import permissions
from app.ext import loader

log = logging.getLogger("axiom.ext.router_proxy")

router = APIRouter(prefix="/api/ext", tags=["plugins-ext"])


def _err(status_code: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"ok": False, "error": message})


async def _dispatch(slug: str, sub_path: str, request: Request) -> Any:
    plugin_router = loader.get_router(slug)
    if plugin_router is None:
        return _err(404, f"plugin '{slug}' is not active or exposes no HTTP routes")
    if not permissions.is_granted(slug, "routes.mount"):
        return _err(403, f"permission denied: routes.mount for plugin '{slug}'")

    rel_path = "/" + sub_path.lstrip("/") if sub_path else "/"
    scope = dict(request.scope)
    scope["path"] = rel_path
    scope["raw_path"] = rel_path.encode("latin-1", errors="ignore")

    matched_route = None
    matched_scope: dict[str, Any] = {}
    partial_match = False

    for route in getattr(plugin_router, "routes", []) or []:
        match, child_scope = route.matches(scope)
        if match == Match.FULL:
            matched_route = route
            matched_scope = child_scope
            break
        if match == Match.PARTIAL:
            partial_match = True

    if matched_route is None:
        if partial_match:
            return _err(405, f"method {request.method} not allowed for '{rel_path}' on plugin '{slug}'")
        return _err(404, f"route '{rel_path}' not found on plugin '{slug}'")

    # Merge extracted path parameters into the request scope so FastAPI resolves them.
    scope.update(matched_scope)
    child_request = Request(scope, receive=request.receive)

    tok = permissions.current_plugin.set(slug)
    try:
        app_callable = getattr(matched_route, "app", None)
        if app_callable is None:
            return _err(500, f"plugin '{slug}' route has no callable handler")
        # Capture ASGI response produced by the matched Starlette/FastAPI APIRoute.
        status_code = 200
        headers: list[tuple[bytes, bytes]] = []
        body_chunks: list[bytes] = []

        async def _send(message: dict[str, Any]) -> None:
            nonlocal status_code, headers
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                headers = list(message.get("headers") or [])
            elif message["type"] == "http.response.body":
                chunk = message.get("body") or b""
                if chunk:
                    body_chunks.append(chunk)

        await app_callable(child_request.scope, child_request.receive, _send)
        from starlette.responses import Response

        body = b"".join(body_chunks)
        resp = Response(content=body, status_code=status_code)
        filtered = [(k, v) for k, v in headers if k.lower() != b"content-length"]
        if any(k.lower() == b"content-type" for k, _ in filtered):
            resp.raw_headers = [(k, v) for k, v in resp.raw_headers if k.lower() != b"content-type"]
        resp.raw_headers.extend(filtered)
        return resp
    except permissions.PermissionDenied as exc:
        return _err(403, f"permission denied: {exc.permission}")
    except Exception:  # noqa: BLE001
        log.exception("Unhandled error in plugin '%s' route '%s'", slug, rel_path)
        return _err(500, f"plugin '{slug}' handler error")
    finally:
        permissions.current_plugin.reset(tok)


@router.api_route("/{slug}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def ext_root_dispatch(slug: str, request: Request):
    """Dispatch requests to an active plugin's root route."""
    return await _dispatch(slug, "", request)


@router.api_route("/{slug}/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def ext_path_dispatch(slug: str, path: str, request: Request):
    """Dispatch requests to an active plugin's dynamic HTTP router."""
    return await _dispatch(slug, path, request)
