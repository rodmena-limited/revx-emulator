"""Conformance against the REAL authenticated recordings (revx-client tests/fixtures, copied
under tests/fixtures/revx_client and byte-checked against the sibling checkout when present).

The recordings are replayed THROUGH the emulator: their books/tapes are pushed as feed data,
the emulator's responses are compared key-for-key and type-for-type with the recordings, and
revx-client (unchanged, real Ed25519 signing over an in-process ASGI transport) parses them.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
import revx_client
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from revx_client import RevxClient
from revx_client.auth import Signer
from revx_client.budget import NullBudget
from revx_client.errors import BadRequest, ClockSkew, Conflict, NotFound, RateLimited
from revx_client.models.market import Side, parse_candles, parse_order_book, parse_trades_page
from revx_client.models.orders import LimitOrderRequest, OrderState, ReplaceOrderRequest
from revx_client.symbols import Symbol
from revx_client.transport import Transport

from revx_emulator.app import create_app
from revx_emulator.config import EmulatorConfig, LimitsConfig, parse_balances
from tests.conftest import API_KEY, FIXTURES, SAMPLE_BALANCES, Clock, fixture_json
from tests.unit.helpers import Api

# The recordings live in the revx-client checkout that IS the installed dev dependency
# (``[tool.uv.sources] revx-client = { path = "../revx-client", editable = true }``), so the
# guard reads them from the imported package rather than from a hard-coded layout.
SIBLING = Path(revx_client.__file__).resolve().parents[2] / "tests" / "fixtures"
COPIES = sorted(p.name for p in (FIXTURES / "revx_client").glob("*.json"))


def shape(value: Any) -> Any:
    """Keys IN ORDER + JSON types, values dropped. Dicts become ordered lists of pairs so a
    reordered key is a difference (dict equality would not see it)."""
    if isinstance(value, dict):
        return [(k, shape(v)) for k, v in value.items()]
    if isinstance(value, list):
        return [shape(v) for v in value[:1]]
    return type(value).__name__


def test_shape_is_order_sensitive() -> None:
    assert shape({"a": 1, "b": "x"}) != shape({"b": "x", "a": 1}), "known positive"
    assert shape({"a": 1, "b": "x"}) == shape({"a": 2, "b": "y"})


@pytest.mark.parametrize("name", COPIES)
def test_copies_match_the_sibling_checkout(name: str) -> None:
    assert COPIES, "no copies to check would make this guard vacuous"
    if not SIBLING.is_dir():
        pytest.fail(f"revx_client imports but its recordings are missing at {SIBLING}")
    assert (FIXTURES / "revx_client" / name).read_bytes() == (SIBLING / name).read_bytes()


@pytest.fixture
def api(client: TestClient, private_key: Ed25519PrivateKey, clock: Clock) -> Api:
    return Api(client, private_key, clock)


def push_recorded_book(client: TestClient) -> dict[str, Any]:
    raw: dict[str, Any] = fixture_json("revx_client/auth_order_book.json")
    levels = {
        side: [[r["p"], r["q"], int(r["no"])] for r in raw["data"][side]]
        for side in ("bids", "asks")
    }
    resp = client.post("/_admin/feed", json={"symbol": "BTC-USD", **levels})
    assert resp.status_code == 200
    return raw


def test_auth_order_book_byte_shape(client: TestClient, api: Api) -> None:
    raw = push_recorded_book(client)
    resp = api.get("/api/1.0/order-book/BTC-USD", "limit=3")
    body = resp.json()
    assert shape(body) == shape(raw), "same keys, same order, same JSON types"
    assert body["metadata"].keys() == raw["metadata"].keys() == {"timestamp"}
    ours, theirs = parse_order_book(body, symbol="BTC/USD"), parse_order_book(raw, symbol="BTC/USD")
    assert ours.bids == theirs.bids and ours.asks == theirs.asks
    assert [r["s"] for r in body["data"]["bids"]] == [r["s"] for r in raw["data"]["bids"]]
    for key in ("aid", "anm", "pc", "pn", "qc", "qn", "ve", "ts"):
        assert body["data"]["asks"][0][key] == raw["data"]["asks"][0][key], key
    assert body["data"]["asks"][0]["pdt"] == body["metadata"]["timestamp"]


def test_auth_trades_byte_shape_and_cursor(client: TestClient, api: Api) -> None:
    raw = fixture_json("revx_client/auth_trades.json")
    trades = [
        {
            "id": str(uuid.UUID(hex=r["tid"])),
            "price": r["p"],
            "quantity": r["q"],
            "timestamp": r["tdt"],
            "side": r["s"],
        }
        for r in raw["data"]
    ]
    assert (
        client.post("/_admin/feed", json={"symbol": "BTC-USD", "trades": trades}).status_code == 200
    )
    body = api.get("/api/1.0/trades/all/BTC-USD", "limit=5").json()
    assert shape(body) == shape(raw)
    for ours, theirs in zip(body["data"], raw["data"], strict=True):
        assert ours == theirs, "every recorded field reproduced (ids, prices, sides, currencies)"
    assert body["metadata"]["next_cursor"] == raw["metadata"]["next_cursor"], (
        "the venue's cursor (base64 date;dashed id) is reproduced byte for byte"
    )
    ours_page = parse_trades_page(body, symbol="BTC/USD")
    theirs_page = parse_trades_page(raw, symbol="BTC/USD")
    assert ours_page.trades == theirs_page.trades


def test_auth_tickers_and_candles_shapes(api: Api) -> None:
    tickers = api.get("/api/1.0/tickers", "symbols=ETH-USD,BTC-USD").json()
    raw = fixture_json("revx_client/auth_tickers.json")
    assert shape(tickers) == shape(raw)
    tape = fixture_json("trades_btc.json")["data"]
    since = tape[-1]["timestamp"] - tape[-1]["timestamp"] % 60_000
    candles = api.get(
        "/api/1.0/candles/BTC-USD", f"interval=1&since={since}&until={since + 300_000}"
    ).json()
    raw_c = fixture_json("revx_client/auth_candles.json")
    assert shape(candles) == shape(raw_c)
    assert len(parse_candles(candles)) == 5 == len(parse_candles(raw_c))


@pytest.mark.parametrize(
    ("path", "fixture"),
    [
        ("/api/1.0/orders/active", "auth_orders_active.json"),
        ("/api/1.0/orders/historical", "auth_orders_historical.json"),
        ("/api/1.0/trades/private/BTC-USD", "auth_private_trades.json"),
    ],
)
def test_empty_pages_are_byte_identical_modulo_timestamp(
    api: Api, path: str, fixture: str, clock: Clock
) -> None:
    recorded = (FIXTURES / "revx_client" / fixture).read_bytes()
    ts = json.loads(recorded)["metadata"]["timestamp"]
    resp = api.get(path)
    assert resp.status_code == 200
    assert resp.content == recorded.replace(str(ts).encode(), str(clock.now_ms).encode())


# -- the real client, end to end -------------------------------------------------------------


@pytest.fixture
async def revx(private_key: Ed25519PrivateKey) -> AsyncIterator[RevxClient]:
    """The real client on a real wall clock (its ClockOffset must agree with the venue)."""
    cfg = EmulatorConfig(
        api_keys={API_KEY: private_key.public_key()},
        balances=parse_balances(SAMPLE_BALANCES),
        limits=LimitsConfig(enabled=True, place_per_s=3),
    )
    app = create_app(cfg)
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://emu/api")
    transport = Transport(
        base_url="http://emu/api",
        signer=Signer(API_KEY, private_key),
        budget=NullBudget(),
        client=http,
    )
    client = RevxClient(transport=transport, region="EEA")
    try:
        yield client
    finally:
        await client.aclose()


def _limit(price: str) -> LimitOrderRequest:
    return LimitOrderRequest(
        symbol=Symbol.parse("BTC-USD"),
        side=Side.buy,
        price=Decimal(price),
        base_size=Decimal("0.0001"),
    )


async def test_revx_client_drives_the_whole_surface(revx: RevxClient) -> None:
    client = revx
    pairs = await client.public.pairs()
    assert pairs["BTC/USD"].quote_step == Decimal("0.01")
    book = await client.market.order_book("BTC-USD", limit=5)
    assert book.region is None and book.best_ask is not None
    assert book.best_ask.price == Decimal("79642.55") and len(book.bids) == 5
    public = await client.public.order_book("BTC-USD", limit=5, region="EEA")
    assert public.bids == book.bids and public.region == "EEA"
    page = await client.market.trades_all("BTC-USD", limit=3)
    assert len(page.trades) == 3 and page.next_cursor
    assert [t.symbol for t in page.trades] == ["BTC/USD"] * 3
    tickers = await client.market.tickers(["BTC-USD"])
    assert tickers[0].bid == Decimal("79628.02") and tickers[0].region is None
    tape = fixture_json("trades_btc.json")["data"]
    candles = await client.market.candles(
        "BTC-USD", interval_min=1, since_ms=tape[-1]["timestamp"], until_ms=tape[0]["timestamp"]
    )
    assert candles and candles[0].volume > 0
    balances = await client.account.balances()
    assert {b.currency: b.available for b in balances}["USD"] == Decimal("500.00")
    ack = await client.orders.place(_limit("79000.00"))
    assert ack.state is OrderState.new
    order = await client.orders.get(ack.venue_order_id)
    assert order.is_open and order.price == Decimal("79000.00")
    balances = await client.account.balances()
    assert {b.currency: b.reserved for b in balances}["USD"] == Decimal("7.90")
    replace = ReplaceOrderRequest(price=Decimal("79001.00"), base_size=Decimal("0.0001"))
    child = await client.orders.replace(ack.venue_order_id, replace)
    assert child.venue_order_id != ack.venue_order_id
    assert (await client.orders.get(child.venue_order_id)).previous_order_id == ack.venue_order_id
    assert (await client.orders.get(ack.venue_order_id)).status is OrderState.replaced
    active = await client.orders.active()
    assert [o.id for o in active] == [child.venue_order_id]
    await client.orders.cancel(child.venue_order_id)
    assert await client.orders.active() == []
    hist = [o async for o in client.orders.iter_historical()]
    assert {o.status for o in hist} == {OrderState.replaced, OrderState.cancelled}
    rejected = await client.orders.place(_limit("79642.55"))
    assert rejected.state is OrderState.rejected, "post-only crossing"
    with pytest.raises(RateLimited) as info:
        await client.orders.place(_limit("79000.00"))  # 4th placement inside one second
    assert info.value.retry_after_ms is not None and 0 < info.value.retry_after_ms <= 334
    with pytest.raises(NotFound):
        await client.orders.get("00000000-0000-4000-8000-000000000000")
    with pytest.raises(BadRequest):
        await client.orders.cancel(child.venue_order_id)  # not open any more
    assert [f async for f in client.orders.iter_private_trades("BTC-USD")] == []


async def test_revx_client_sees_clock_skew_and_conflicts(revx: RevxClient) -> None:
    client = revx
    ack = await client.orders.place(_limit("79000.00"))
    with pytest.raises(Conflict) as info:
        await client.orders.place(
            _limit("79000.00").model_copy(update={"client_order_id": ack.client_order_id})
        )
    assert not isinstance(info.value, ClockSkew) and info.value.status == 409
    faults = client.transport._client  # the underlying httpx client reaches /_admin too
    await faults.post("/../_admin/faults", json={"clock_skew": {"offset_ms": 120_000}})
    with pytest.raises(ClockSkew):
        await client.account.balances()
