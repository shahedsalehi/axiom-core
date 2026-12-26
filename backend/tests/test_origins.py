"""The Origin allowlist is this machine's own addresses, computed — not a written list.

The bug this replaces: the list named `192.168.8.227`, the machine became `192.168.8.212`,
and a phone on the same Wi-Fi was refused at login with `403 Origin not allowed`. Nothing in
the UI could explain that, and no test could catch it because the test asserted the same
stale constant.
"""

from __future__ import annotations

import socket

import pytest

from app.core import origins


@pytest.fixture(autouse=True)
def _fresh():
    origins.reset_cache()
    yield
    origins.reset_cache()


def test_loopback_is_always_included():
    listed = origins.local_origins()
    for origin in ("http://localhost:5173", "http://127.0.0.1:8000", "http://[::1]:5173"):
        assert origin in listed, origin


def test_every_local_address_is_included_on_every_app_port():
    listed = set(origins.local_origins())
    for address in origins.local_addresses():
        for port in origins.APP_PORTS:
            assert f"http://{address}:{port}" in listed, (address, port)


def test_the_machine_name_and_mdns_name_are_included():
    listed = origins.local_origins()
    host = socket.gethostname().lower()
    assert f"http://{host}:5173" in listed
    assert f"http://{host}.local:5173" in listed


def test_extra_origins_are_added_and_deduplicated():
    listed = origins.local_origins(extra=["https://desk.example.com", "http://localhost:5173"])
    assert listed.count("http://localhost:5173") == 1
    assert "https://desk.example.com" in listed


def test_the_cache_can_be_refreshed():
    first = origins.local_origins(extra=["http://a.example:1"])
    assert "http://a.example:1" in first
    # Cached: the new extra is not visible yet...
    assert "http://b.example:2" not in origins.local_origins(extra=["http://b.example:2"])
    # ...until a refresh, which is what the TTL does after a network change.
    assert "http://b.example:2" in origins.local_origins(
        extra=["http://b.example:2"], refresh=True
    )


def test_local_addresses_never_contains_loopback():
    assert all(not address.startswith("127.") for address in origins.local_addresses())
