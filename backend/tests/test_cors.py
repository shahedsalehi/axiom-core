"""CORS lockdown tests (brief: security)."""

from fastapi.testclient import TestClient

from app.main import app


def test_same_origin_no_origin():
    client = TestClient(app)
    resp = client.get("/api/health")
    assert resp.status_code == 200


def test_allowlisted_origin_not_blocked():
    client = TestClient(app)
    resp = client.get("/api/health", headers={"Origin": "http://localhost:5173"})
    assert resp.status_code != 403
    assert resp.status_code == 200
    # and this machine's own LAN address, whatever it is today
    from app.core.origins import local_addresses

    for address in local_addresses()[:3]:
        resp2 = client.get("/api/health", headers={"Origin": f"http://{address}:5173"})
        assert resp2.status_code == 200, f"{address} was blocked"


def test_phone_frontend_origins_allowed():
    """The phone reaches the UI on this machine's LAN/Tailscale address, on 5173/4173.

    These used to be four hardcoded IPs, and one of them stopped being this machine's
    address — so a phone on the same Wi-Fi got `403 Origin not allowed` at login. The set is
    computed now, and this asserts the computed answers rather than a frozen list.
    """
    from app.core.origins import local_addresses

    client = TestClient(app)
    addresses = local_addresses()
    assert addresses, "no local IPv4 address was detected on this machine"
    for address in addresses:
        for port in (5173, 4173):
            origin = f"http://{address}:{port}"
            resp = client.get("/api/health", headers={"Origin": origin})
            assert resp.status_code == 200, f"{origin} was blocked"


def test_a_foreign_lan_address_is_still_blocked():
    """Only THIS machine's addresses are allowed; another box on the LAN is not."""
    from app.core.origins import local_addresses

    client = TestClient(app)
    mine = set(local_addresses())
    foreign = "192.168.8.99"
    if foreign in mine:  # pragma: no cover - only if the test box happens to own it
        foreign = "192.168.8.100"
    resp = client.get("/api/health", headers={"Origin": f"http://{foreign}:5173"})
    assert resp.status_code == 403
    assert resp.json().get("detail") == "Origin not allowed"


def test_evil_origin_blocked():
    client = TestClient(app)
    resp = client.get("/api/health", headers={"Origin": "http://evil.example"})
    assert resp.status_code == 403
    assert resp.json().get("detail") == "Origin not allowed"


def test_custom_origin_requires_operator_configuration(monkeypatch):
    from app.core import origins
    from app.main import _allowed_origins

    origin = "https://desk.example.test"
    monkeypatch.delenv("AXIOM_CORS_ORIGINS", raising=False)
    monkeypatch.setattr(origins, "_cache", None)
    local = origins.local_origins()
    origins.reset_cache()
    assert _allowed_origins() == local

    client = TestClient(app)
    assert client.get("/api/health", headers={"Origin": origin}).status_code == 403

    monkeypatch.setenv("AXIOM_CORS_ORIGINS", origin)
    origins.reset_cache()
    allowed = client.get("/api/health", headers={"Origin": origin})
    assert allowed.status_code == 200
    assert allowed.headers["Access-Control-Allow-Origin"] == origin


def test_evil_origin_with_valid_token(monkeypatch):
    monkeypatch.setenv("AXIOM_API_TOKEN", "s3cret-token-123")
    client = TestClient(app)
    # evil without token still 403
    resp0 = client.get("/api/health", headers={"Origin": "http://evil.example"})
    assert resp0.status_code == 403
    # evil with correct token -> allowed
    resp = client.get(
        "/api/health",
        headers={"Origin": "http://evil.example", "X-Axiom-Token": "s3cret-token-123"},
    )
    assert resp.status_code != 403
    assert resp.status_code == 200
    # wrong token -> still blocked
    resp2 = client.get(
        "/api/health",
        headers={"Origin": "http://evil.example", "X-Axiom-Token": "wrong"},
    )
    assert resp2.status_code == 403
    # token must be read at request time; clearing it re-blocks
    monkeypatch.delenv("AXIOM_API_TOKEN", raising=False)
    resp3 = client.get(
        "/api/health",
        headers={"Origin": "http://evil.example", "X-Axiom-Token": "s3cret-token-123"},
    )
    assert resp3.status_code == 403
