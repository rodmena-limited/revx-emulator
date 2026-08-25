"""Prometheus metrics: HEAD == GET on /metrics, requests by route/status, fills by model,
bucket gauges, faults gauge; probes still HEAD-capable."""

from __future__ import annotations

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from revx_emulator.metrics import route_label
from tests.conftest import Clock
from tests.unit.helpers import Api, ack_of


@pytest.mark.parametrize("path", ["/healthz", "/readyz", "/metrics"])
def test_head_equals_get(client: TestClient, path: str) -> None:
    client.head(path), client.get(path)  # warm-up: /metrics counts its own GET/HEAD label rows
    head, get = client.head(path), client.get(path)
    assert get.status_code == head.status_code == 200
    assert head.content == b"" and head.headers["content-length"] == str(len(get.content))
    assert dict(head.headers) == dict(get.headers)


def test_requests_fills_and_buckets_are_exported(
    client: TestClient, private_key: Ed25519PrivateKey, clock: Clock
) -> None:
    api = Api(client, private_key, clock)
    client.get("/api/2.0/public/order-book/BTC-USD", params={"limit": 3})
    client.get("/api/2.0/public/order-book/ETH-BTC")
    client.get("/api/1.0/balances")  # 401
    oid = ack_of(api.market("m-1", "buy", base_size="0.0001"))["venue_order_id"]
    api.get(f"/api/1.0/orders/fills/{oid}")
    ack_of(api.limit("l-1", "buy", "79600.00", "0.0001"))
    client.post(
        "/_admin/feed",
        json={"symbol": "BTC-USD", "trades": [{"price": "79599.00", "quantity": "0.0001"}]},
    )
    text = client.get("/metrics").text
    assert text.startswith("# HELP revx_emulator_requests_total")
    book = 'route="/api/2.0/public/order-book/{symbol}",status="200"} 1.0'
    assert f'revx_emulator_requests_total{{method="GET",{book}' in text
    assert 'route="/api/2.0/public/order-book/{symbol}",status="400"} 1.0' in text
    assert 'route="/api/1.0/balances",status="401"} 1.0' in text
    assert 'route="/api/1.0/orders/fills/{id}",status="200"} 1.0' in text
    assert 'revx_emulator_fills_total{model="queue"} 1.0' in text
    assert 'revx_emulator_fills_total{model="trade_through"} 1.0' in text
    assert 'revx_emulator_fills_total{model="intensity"} 0.0' in text
    assert 'revx_emulator_bucket_tokens{bucket="place_per_day"} 1000.0' in text
    assert 'revx_emulator_faults_active{fault="storm_429"} 0.0' in text
    assert "revx_emulator_orders_open 0.0" in text
    assert 'revx_emulator_feed_updates_total{kind="prints"} 1.0' in text
    client.post("/_admin/faults", json={"storm_429": True})
    assert 'revx_emulator_faults_active{fault="storm_429"} 1.0' in client.get("/metrics").text
    assert client.get("/metrics").headers["content-type"].startswith("text/plain")


def test_route_labels_are_bounded() -> None:
    assert route_label("/api/1.0/orders/abc-123") == "/api/1.0/orders/{id}"
    assert route_label("/api/1.0/orders/active") == "/api/1.0/orders/active"
    assert route_label("/api/1.0/trades/private/BTC-USD") == "/api/1.0/trades/private/{symbol}"
    assert route_label("/api/1.0/candles/ETH-USD") == "/api/1.0/candles/{symbol}"
    assert route_label("/_admin/faults/storm_429") == "/_admin/faults/{name}"
    assert route_label("/whatever") == "other"
