"""Which `Origin` values belong to *this* Axiom instance.

The CORS lockdown middleware rejects a cross-origin request unless its Origin is
allowlisted, and the allowlist used to be a hand-written list of IPs — including a
`192.168.8.227` that stopped being this machine's address. The symptom is a phone on the
same Wi-Fi getting `403 {"detail": "Origin not allowed"}` at login, with nothing in the UI
explaining why.

The right set is not a constant: it is **this machine's own addresses**, on the ports the
app is served from. So it is computed:

* loopback (`localhost`, `127.0.0.1`, `[::1]`)
* every local IPv4 address (the LAN, a Tailscale `100.x` adapter, WSL's bridge)
* the machine name and `<name>.local` (mDNS, which is what a phone often resolves)
* anything an operator adds via `AXIOM_CORS_ORIGINS` (a reverse proxy domain, a tunnel)

An address that is not this machine's cannot appear here, so DNS rebinding — an attacker's
domain pointing at this IP — is still rejected: its Origin is its own name, not ours. The
cache only exists because `getaddrinfo` is not free and this is consulted per request; a
DHCP lease change is picked up within the TTL without a restart.
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from collections.abc import Iterable

log = logging.getLogger("axiom.core.origins")

#: The ports the app is served from: the dev UI, the preview build, and the API.
APP_PORTS: tuple[int, ...] = (5173, 4173, 8000)
#: How long a computed set is reused. Long enough to be free, short enough to follow DHCP.
REFRESH_SECONDS = 60.0

_lock = threading.Lock()
_cache: tuple[float, list[str]] | None = None


def local_addresses() -> list[str]:
    """IPv4 addresses of this machine (never raises, may be incomplete)."""
    found: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            address = str(info[4][0])
            if address and not address.startswith("127."):
                found.add(address)
    except OSError:  # no hostname resolution, e.g. a stripped container
        log.debug("could not resolve the machine name", exc_info=True)
    # The primary outbound interface. A UDP connect sends no packet; it only selects a route.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("8.8.8.8", 80))
            address = str(probe.getsockname()[0])
            if address and not address.startswith("127."):
                found.add(address)
    except OSError:
        log.debug("could not determine the primary address", exc_info=True)
    return sorted(found)


def _host_names() -> set[str]:
    names = {"localhost", "127.0.0.1", "[::1]"}
    try:
        host = socket.gethostname().strip()
    except OSError:
        host = ""
    if host:
        names.add(host)
        names.add(host.lower())
        # mDNS: phones reach a Windows box as <name>.local far more reliably than by name.
        names.add(f"{host.lower()}.local")
    names.update(local_addresses())
    return names


def local_origins(
    ports: Iterable[int] = APP_PORTS,
    extra: Iterable[str] = (),
    *,
    refresh: bool = False,
) -> list[str]:
    """Every `scheme://host:port` that is this machine, plus ``extra``. Cached for a minute."""
    global _cache
    with _lock:
        now = time.monotonic()
        if not refresh and _cache is not None and now - _cache[0] < REFRESH_SECONDS:
            return list(_cache[1])
        origins: list[str] = []
        for name in sorted(_host_names()):
            for port in ports:
                origins.append(f"http://{name}:{port}")
        for origin in extra:
            clean = str(origin or "").strip()
            if clean and clean not in origins:
                origins.append(clean)
        _cache = (now, origins)
        return list(origins)


def reset_cache() -> None:
    """Forget the computed set (tests, and after a network change)."""
    global _cache
    with _lock:
        _cache = None


__all__ = [
    "APP_PORTS",
    "REFRESH_SECONDS",
    "local_addresses",
    "local_origins",
    "reset_cache",
]
