"""Every fault: the effect appears when switched on and disappears when switched off."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import MutableMapping
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from revx_emulator.app import create_app
from revx_emulator.clock import VenueClock
from revx_emulator.config import EmulatorConfig
from revx_emulator.faults import ConnectionDropped, FaultError, FaultMiddleware, FaultState
from tests.conftest import API_KEY, Clock
from tests.unit.helpers import Api, ack_of

FAULTS = "/_admin/faults"
BOOK = "/api/2.0/public/order-book/BTC-USD"


@pytest.fixture
def api(client: TestClient, private_key: Ed25519PrivateKey, clock: Clock) -> Api:
    return Api(client, private_key, clock)


def set_fault(client: TestClient, name: str, config: Any = True) -> dict[str, Any]:
    resp = client.post(FAULTS, json={name: config})
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


def test_listing_and_validation(client: TestClient) -> None:
    body = client.get(FAULTS).json()
    assert body["active"] == {} and "storm_429" in body["known"] and len(body["known"]) == 11
    assert client.post(FAULTS, json={"nope": True}).status_code == 400
    assert client.post(FAULTS, json={"post_5xx": {"status": 200}}).status_code == 400
    assert client.post(FAULTS, json={"clock_skew": {}}).status_code == 400
    assert client.post(FAULTS, json={"revoked_key": {}}).status_code == 400
    assert client.post(FAULTS, json=[1]).status_code == 400
    assert client.post(FAULTS, json={"name": "storm_429", "config": {"retry_after_ms": 5}})
    assert client.get(FAULTS).json()["active"]["storm_429"]["retry_after_ms"] == 5
    assert client.delete(f"{FAULTS}/nope").status_code == 404
    assert client.delete(f"{FAULTS}/storm_429").json()["active"] == {}
    with pytest.raises(FaultError):
        FaultState(VenueClock(lambda: 0)).set("storm_429", "yes")  # type: ignore[arg-type]


def test_storm_429(client: TestClient, api: Api) -> None:
    assert client.get(BOOK).status_code == 200
    set_fault(client, "storm_429", {"retry_after_ms": 2500, "remaining": 2})
    resp = client.get(BOOK)
    assert resp.status_code == 429 and resp.headers["retry-after"] == "2500"
    assert resp.json()["message"] == "Rate limit exceeded"
    assert api.get("/api/1.0/balances").status_code == 429, "authenticated calls too"
    assert client.get("/healthz").status_code == 200, "the probe is not the venue"
    assert client.get(BOOK).status_code == 200, "remaining=2 exhausted: the storm is over"
    assert client.get(FAULTS).json() == {**client.get(FAULTS).json(), "active": {}}
    assert client.get(FAULTS).json()["hits"]["storm_429"] == 2
    set_fault(client, "storm_429", True)
    assert client.get(BOOK).status_code == 429
    client.delete(FAULTS)
    assert client.get(BOOK).status_code == 200


def test_post_5xx_creates_nothing(client: TestClient, api: Api) -> None:
    set_fault(client, "post_5xx", {"status": 502})
    resp = api.limit("f-1", "buy", "79000.00", "0.0001")
    assert resp.status_code == 502 and list(resp.json()) == ["message", "error_id", "timestamp"]
    assert api.get("/api/1.0/orders/active").json()["data"] == []
    assert api.balances()["USD"]["reserved"] == "0.00"
    assert api.get("/api/1.0/balances").status_code == 200, "only POST /orders is hit"
    client.delete(f"{FAULTS}/post_5xx")
    ack_of(api.limit("f-1", "buy", "79000.00", "0.0001"))
    assert len(api.get("/api/1.0/orders/active").json()["data"]) == 1


def test_timeout_after_accept_delay_mode_creates_the_order(client: TestClient, api: Api) -> None:
    set_fault(client, "timeout_after_accept", {"mode": "delay", "delay_ms": 150})
    t0 = time.monotonic()
    ack = ack_of(api.limit("t-1", "buy", "79000.00", "0.0001"))
    assert time.monotonic() - t0 >= 0.15, "the response was held"
    assert [o["id"] for o in api.get("/api/1.0/orders/active").json()["data"]] == [
        ack["venue_order_id"]
    ]
    client.delete(FAULTS)
    t0 = time.monotonic()
    ack_of(api.limit("t-2", "buy", "79000.00", "0.0001"))
    assert time.monotonic() - t0 < 0.15


def test_timeout_after_accept_is_not_burnt_by_rejected_or_unsigned_posts(
    client: TestClient, api: Api
) -> None:
    """Contract: order CREATED, response dropped. A POST that never creates an order (unsigned
    401, malformed 400) must leave ``remaining`` and ``hits`` untouched (negative control)."""
    set_fault(client, "timeout_after_accept", {"mode": "delay", "delay_ms": 10, "remaining": 1})
    assert client.post("/api/1.0/orders", json={}).status_code == 401
    assert api.post("/api/1.0/orders", {"client_order_id": "x"}).status_code == 400
    faults = client.get(FAULTS).json()
    assert faults["active"]["timeout_after_accept"]["remaining"] == 1
    assert faults["hits"]["timeout_after_accept"] == 0
    ack_of(api.limit("t-3", "buy", "79000.00", "0.0001"))
    faults = client.get(FAULTS).json()
    assert faults["active"] == {} and faults["hits"]["timeout_after_accept"] == 1


def test_timeout_after_accept_drop_mode_closes_after_the_status_line(
    config: EmulatorConfig, private_key: Ed25519PrivateKey, clock: Clock
) -> None:
    app = create_app(config)
    with TestClient(app, raise_server_exceptions=False) as c:
        api = Api(c, private_key, clock)
        set_fault(c, "timeout_after_accept", {"mode": "drop", "remaining": 1})
        resp = api.limit("d-1", "buy", "79000.00", "0.0001")
        assert resp.status_code == 200 and resp.content == b"", "status line only, no body"
        assert int(resp.headers["content-length"]) > 0, "the body the client never got"
        active = api.get("/api/1.0/orders/active").json()["data"]
        assert [o["client_order_id"] for o in active] == ["d-1"], "the order WAS created"
        ack_of(api.limit("d-2", "buy", "79000.00", "0.0001")), "remaining=1: back to normal"


async def test_drop_is_a_real_connection_close() -> None:
    """At the ASGI level the middleware sends ``http.response.start`` and then raises, which is
    what makes uvicorn close the socket (integration suite proves the wire effect)."""
    faults = FaultState(VenueClock(lambda: 0))
    faults.set("venue_down", True)
    sent: list[dict[str, Any]] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        raise AssertionError("must not reach the app")

    async def send(message: MutableMapping[str, Any]) -> None:
        sent.append(dict(message))

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b""}

    mw = FaultMiddleware(inner, faults, lambda: 0)
    with pytest.raises(ConnectionDropped):
        await mw({"type": "http", "path": "/api/1.0/balances", "method": "GET"}, receive, send)
    assert [m["type"] for m in sent] == ["http.response.start"]
    assert faults.hits["venue_down"] == 1


def test_malformed_body_truncate_and_garbage(client: TestClient, api: Api) -> None:
    assert api.get("/api/1.0/balances").json()
    set_fault(client, "malformed_body", {"mode": "truncate"})
    resp = api.get("/api/1.0/balances")
    assert resp.status_code == 200 and int(resp.headers["content-length"]) == len(resp.content)
    with pytest.raises(ValueError):
        json.loads(resp.content)
    assert client.get("/_admin/state").status_code == 200, "admin bodies are left alone"
    set_fault(client, "malformed_body", {"mode": "garbage", "paths": "/api/2.0/"})
    assert api.get("/api/1.0/balances").json(), "path filter: 1.0 is untouched"
    garbage = client.get(BOOK)
    assert garbage.status_code == 200 and garbage.content.startswith(b"\x00\xff")
    client.delete(FAULTS)
    assert client.get(BOOK).json()["data"]["bids"]


def test_duplicate_and_out_of_order_fills(client: TestClient, api: Api, clock: Clock) -> None:
    oid = ack_of(api.market("m-1", "buy", base_size="0.0001"))["venue_order_id"]
    clock.now_ms += 1
    api.market("m-2", "sell", base_size="0.0001")
    fills = api.get("/api/1.0/trades/private/BTC-USD").json()["data"]
    assert [f["s"] for f in fills] == ["sell", "buy"], "newest first"
    set_fault(client, "duplicate_fills", True)
    dup = api.get("/api/1.0/trades/private/BTC-USD").json()["data"]
    assert [f["tid"] for f in dup] == [fills[0]["tid"]] * 2 + [fills[1]["tid"]] * 2
    assert len(api.get(f"/api/1.0/orders/fills/{oid}").json()["data"]) == 2
    client.delete(f"{FAULTS}/duplicate_fills")
    set_fault(client, "out_of_order_fills", True)
    assert [f["s"] for f in api.get("/api/1.0/trades/private/BTC-USD").json()["data"]] == [
        "buy",
        "sell",
    ]
    client.delete(FAULTS)
    assert api.get("/api/1.0/trades/private/BTC-USD").json()["data"] == fills


def test_clock_skew_moves_the_venue_clock(client: TestClient, api: Api, clock: Clock) -> None:
    now = client.get("/_admin/state").json()["emulator"]["now"]
    assert now == clock.now_ms
    set_fault(client, "clock_skew", {"offset_ms": 60_000})
    assert client.get("/_admin/state").json()["emulator"]["now"] == clock.now_ms + 60_000
    resp = api.get("/api/1.0/balances")  # signed with the client's (true) clock
    assert resp.status_code == 409 and resp.json()["message"] == "Request timestamp is too old"
    assert resp.json()["timestamp"] == clock.now_ms + 60_000, "error bodies carry venue time"
    set_fault(client, "clock_skew", {"offset_ms": -60_000})
    resp = api.get("/api/1.0/balances")
    assert (
        resp.status_code == 409 and resp.json()["message"] == "Request timestamp is in the future"
    )
    set_fault(client, "clock_skew", {"offset_ms": 20_000})
    assert api.get("/api/1.0/balances").status_code == 200, "inside the 30 s window"
    client.delete(f"{FAULTS}/clock_skew")
    assert client.get("/_admin/state").json()["emulator"]["now"] == clock.now_ms
    assert api.get("/api/1.0/balances").status_code == 200


def test_revoked_key_hits_one_key_only(
    config: EmulatorConfig, private_key: Ed25519PrivateKey, clock: Clock
) -> None:
    other_key = Ed25519PrivateKey.generate()
    other_id = "9" * 64
    keys = {API_KEY: private_key.public_key(), other_id: other_key.public_key()}
    cfg = EmulatorConfig(**{**config.__dict__, "api_keys": keys})
    with TestClient(create_app(cfg)) as c:
        one, two = Api(c, private_key, clock), Api(c, other_key, clock, api_key=other_id)
        assert (
            one.get("/api/1.0/balances").status_code
            == two.get("/api/1.0/balances").status_code
            == 200
        )
        body = set_fault(c, "revoked_key", {"api_key": API_KEY})
        assert body["active"]["revoked_key"]["api_keys"] == [API_KEY[:6] + "…"]
        assert API_KEY not in json.dumps(body), "the key id is never echoed in full"
        assert one.get("/api/1.0/balances").status_code == 401
        assert two.get("/api/1.0/balances").status_code == 200, "the other key keeps working"
        c.delete(f"{FAULTS}/revoked_key")
        assert one.get("/api/1.0/balances").status_code == 200


def test_venue_down_window(
    config: EmulatorConfig, private_key: Ed25519PrivateKey, clock: Clock
) -> None:
    with TestClient(create_app(config), raise_server_exceptions=False) as c:
        api = Api(c, private_key, clock)
        set_fault(c, "venue_down", {"duration_ms": 5_000})
        dropped = c.get(BOOK)
        assert dropped.content == b"" and dropped.headers["content-length"] == "2"
        assert api.get("/api/1.0/balances").content == b""
        assert c.get("/_admin/state").status_code == 200, "the operator plane stays up"
        assert c.get("/healthz").content == b"", "probes see the venue down too"
        clock.now_ms += 5_000
        assert c.get(BOOK).json()["data"]["bids"], "the window closed by itself"
        assert c.get(FAULTS).json()["active"] == {}
        set_fault(c, "venue_down", {"remaining": 1})
        assert c.get(BOOK).content == b""
        assert c.get(BOOK).json()["data"]["bids"]


def test_post_only_race_rejects_the_next_n(client: TestClient, api: Api) -> None:
    set_fault(client, "post_only_race", {"remaining": 2})
    assert ack_of(api.limit("r-1", "buy", "79000.00", "0.0001"))["state"] == "rejected"
    assert (
        ack_of(api.limit("r-2", "sell", "80000.00", "0.0001", instructions=[]))["state"] == "new"
    ), "not post-only: untouched"
    assert ack_of(api.limit("r-3", "buy", "79000.00", "0.0001"))["state"] == "rejected"
    assert client.get(FAULTS).json()["active"] == {}
    assert ack_of(api.limit("r-4", "buy", "79000.00", "0.0001"))["state"] == "new"
    hist = api.get("/api/1.0/orders/historical", "order_states=rejected").json()["data"]
    assert [o["client_order_id"] for o in hist] == ["r-3", "r-1"]


def test_reset_clears_faults(client: TestClient) -> None:
    set_fault(client, "storm_429", True)
    assert client.get(BOOK).status_code == 429
    assert client.post("/_admin/reset").status_code == 200
    assert client.get(BOOK).status_code == 200 and client.get(FAULTS).json()["active"] == {}


async def test_delay_uses_the_event_loop_not_a_blocking_sleep(client: TestClient) -> None:
    """A held response must not stall the emulator: run the ASGI app directly with a 50 ms
    hold while another coroutine keeps making progress."""
    faults: FaultState = client.app.state.faults  # type: ignore[attr-defined]
    faults.set("timeout_after_accept", {"mode": "delay", "delay_ms": 50})
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        for _ in range(5):
            await asyncio.sleep(0.005)
            ticks += 1

    captured: list[dict[str, Any]] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}", "more_body": False})

    async def send(message: MutableMapping[str, Any]) -> None:
        captured.append(dict(message))

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b""}

    mw = FaultMiddleware(inner, faults, lambda: 0)
    scope = {"type": "http", "path": "/api/1.0/orders", "method": "POST"}
    await asyncio.gather(mw(scope, receive, send), ticker())
    assert ticks == 5 and [m["type"] for m in captured][-1] == "http.response.body"
    faults.clear()


def test_replace_404_hits_only_PUT_orders_and_clears_by_count(
    client: TestClient, api: Api
) -> None:
    """The parent-lookup race crypto-trader measured live (433 PUT-404s on 2026-08-31,
    their #123): the venue answers 404 naming the id in the path, the parent may or may
    not be live. Both directions: the fault 404s exactly ``remaining`` PUTs (place and
    reads untouched), then a PUT works again - and the 404 body carries the live venue's
    exact sentence shape, because the client-side classifier keys on it."""
    ack = ack_of(api.limit("r-1", "buy", "79000.00", "0.0001"))
    vid = ack["venue_order_id"]
    set_fault(client, "replace_404", {"remaining": 2})
    for _ in range(2):
        resp = api.put(
            f"/api/1.0/orders/{vid}",
            {"client_order_id": f"r-{time.monotonic_ns()}", "price": "78999.00"},
        )
        assert resp.status_code == 404
        assert f"Active order with ID '{vid}' not found." == resp.json()["message"]
    assert api.get("/api/1.0/orders/active").status_code == 200, "reads untouched"
    assert len(api.get("/api/1.0/orders/active").json()["data"]) == 1, "the parent LIVES"
    resp = api.put(
        f"/api/1.0/orders/{vid}",
        {"client_order_id": "r-after", "price": "78999.00", "base_size": "0.0001"},
    )
    assert resp.status_code in (200, 201), "count exhausted: the fault cleared itself"
