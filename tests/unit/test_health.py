"""House rule: /healthz and /readyz answer HEAD exactly like GET (status + headers), empty body."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from revx_emulator.app import create_app
from revx_emulator.config import EmulatorConfig
from tests.conftest import Clock

PROBES = ["/healthz", "/readyz"]


@pytest.mark.parametrize("path", PROBES)
def test_head_matches_get_exactly(client: TestClient, path: str) -> None:
    get = client.get(path)
    head = client.head(path)
    assert get.status_code == 200
    assert head.status_code == get.status_code
    assert head.content == b""
    assert dict(head.headers) == dict(get.headers), "HEAD must carry the same headers as GET"
    assert head.headers["content-length"] == str(len(get.content))
    assert get.headers["content-type"] == "application/json"


def test_negative_control_get_only_route_head_differs(client: TestClient) -> None:
    """The parity check must be able to go red: a GET-only route answers HEAD with 405."""
    get = client.get("/_admin/state")
    head = client.head("/_admin/state")
    assert get.status_code == 200
    assert head.status_code == 405
    assert dict(head.headers) != dict(get.headers)


def test_readyz_degraded_keeps_head_parity(
    tmp_path_factory: pytest.TempPathFactory, clock: Clock
) -> None:
    """A HEAD readiness probe must see the same 503 a GET would when fixtures failed to load."""
    missing = tmp_path_factory.mktemp("fixtures") / "does-not-exist"
    with TestClient(create_app(EmulatorConfig(fixtures_dir=missing, now_ms=clock))) as c:
        get = c.get("/readyz")
        head = c.head("/readyz")
        assert get.status_code == 503
        assert head.status_code == 503
        assert head.content == b""
        assert dict(head.headers) == dict(get.headers)
        assert get.json()["status"] == "degraded"
        assert get.json()["load_error"].startswith("FileNotFoundError")
        # liveness is independent of fixtures; public data answers 503 rather than serving nothing
        assert c.get("/healthz").status_code == 200
        assert c.get("/api/2.0/public/order-book/BTC-USD").status_code == 503


def test_readyz_reports_symbols(client: TestClient) -> None:
    body = client.get("/readyz").json()
    assert body == {"status": "ok", "fixtures": "loaded", "symbols": ["BTC/USD", "ETH/USD"]}


@pytest.mark.parametrize("path", PROBES)
def test_wrong_method_is_405_with_allow(client: TestClient, path: str) -> None:
    resp = client.post(path)
    assert resp.status_code == 405
    allow = {m.strip() for m in resp.headers.get("allow", "").split(",")}
    assert {"GET", "HEAD"} <= allow


def test_probe_response_strips_body_itself(client: TestClient) -> None:
    """Sensitive at the ASGI level: TestClient and uvicorn both drop HEAD bodies by HTTP framing,
    so the byte-level check must look at the Response object the handler built."""
    from starlette.requests import Request

    from revx_emulator.routes.health import _readyz, probe_response

    def build(method: str) -> Request:
        scope = {"type": "http", "method": method, "headers": [], "app": client.app}
        return Request(scope)

    get = probe_response(build("GET"), _readyz)
    head = probe_response(build("HEAD"), _readyz)
    assert get.status_code == head.status_code == 200
    assert get.body != b"" and head.body == b""
    assert dict(head.headers) == dict(get.headers)
    assert head.headers["content-length"] == str(len(get.body))
