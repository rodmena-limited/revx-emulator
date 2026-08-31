"""Order lifecycle against the static fixture book (BTC/USD best bid 79628.02 / ask 79642.55):
post-only resting + rejection on cross, replace (new id, previous_order_id), cancel, cancel-all,
market ioc with the 9 bps taker fee, reserved accounting, fills and private trades, pagination
shapes, duplicate client_order_id, deterministic ids. Parsed with revx-client's models."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from revx_client.models.orders import (
    Order,
    OrderState,
    parse_fills,
    parse_fills_page,
    parse_order,
    parse_orders,
    parse_orders_page,
    parse_place_ack,
)

from revx_emulator.app import create_app
from revx_emulator.config import EmulatorConfig, EngineConfig
from tests.conftest import Clock
from tests.unit.helpers import Api, ack_of

BEST_BID, BEST_ASK = "79628.02", "79642.55"


@pytest.fixture
def api(client: TestClient, private_key: Ed25519PrivateKey, clock: Clock) -> Api:
    return Api(client, private_key, clock)


def test_post_only_rests_and_reserves_quote(api: Api, clock: Clock) -> None:
    before = api.balances()
    ack = ack_of(api.limit("c-1", "buy", "79000.00", "0.0001"))
    assert ack["client_order_id"] == "c-1" and ack["state"] == "new"
    parsed = parse_place_ack({"data": [ack]})
    assert parsed.state is OrderState.new and parsed.venue_order_id == ack["venue_order_id"]
    after = api.balances()
    assert Decimal(after["USD"]["available"]) == Decimal(before["USD"]["available"]) - Decimal(
        "7.9"
    )
    assert after["USD"]["reserved"] == "7.90" and after["USD"]["total"] == before["USD"]["total"]
    row = api.order(ack["venue_order_id"])
    order = parse_order({"data": row})
    assert isinstance(order, Order) and order.status is OrderState.new and order.is_open
    assert order.price == Decimal("79000.00") and order.leaves_quantity == Decimal("0.0001")
    assert order.time_in_force == "gtc" and order.execution_instructions == ("post_only",)
    assert order.created_date == clock.now_ms and order.total_fee == 0
    assert row["symbol"] == "BTC/USD" and row["type"] == "limit"
    active = api.get("/api/1.0/orders/active").json()
    assert list(active["metadata"]) == ["next_cursor", "timestamp"]  # recorded key order
    assert [o.id for o in parse_orders(active)] == [ack["venue_order_id"]]
    assert api.get("/api/1.0/orders/active", "symbols=ETH-USD").json()["data"] == []
    assert api.get("/api/1.0/orders/active", "side=buy&types=limit").json()["data"] != []
    assert api.get("/api/1.0/orders/historical").json()["data"] == []


def test_post_only_that_would_cross_is_rejected(api: Api) -> None:
    before = api.balances()
    ack = ack_of(api.limit("x-1", "buy", BEST_ASK, "0.0001"))  # at the ask: crosses
    assert ack["state"] == "rejected"
    assert api.balances() == before, "a rejected order reserves nothing"
    assert api.get("/api/1.0/orders/active").json()["data"] == []
    hist = parse_orders_page(api.get("/api/1.0/orders/historical").json())
    assert [o.status for o in hist.orders] == [OrderState.rejected] and hist.next_cursor is None
    # negative control: one tick inside the spread rests
    assert ack_of(api.limit("x-2", "buy", "79642.54", "0.0001"))["state"] == "new"
    # sells cross at the bid
    assert ack_of(api.limit("x-3", "sell", BEST_BID, "0.0001"))["state"] == "rejected"
    assert ack_of(api.limit("x-4", "sell", "79628.03", "0.0001"))["state"] == "new"


def test_post_only_cross_http_400_mode(
    config: EmulatorConfig, private_key: Ed25519PrivateKey, clock: Clock
) -> None:
    cfg = EmulatorConfig(
        **{**config.__dict__, "engine": EngineConfig(post_only_reject_mode="http_400")}
    )
    with TestClient(create_app(cfg)) as c:
        api = Api(c, private_key, clock)
        resp = api.limit("x-1", "buy", BEST_ASK, "0.0001")
        assert resp.status_code == 400
        assert resp.json()["message"] == "Post-only order would cross the book"
        assert api.get("/api/1.0/orders/historical").json()["data"] == []


def test_replace_returns_new_id_and_links_parent(api: Api, clock: Clock) -> None:
    parent = ack_of(api.limit("r-1", "buy", "79000.00", "0.0001"))["venue_order_id"]
    clock.now_ms += 1
    resp = api.put(
        f"/api/1.0/orders/{parent}",
        {
            "client_order_id": "r-2",
            "base_size": "0.0002",
            "price": "79100.00",
            "execution_instructions": ["post_only"],
        },
    )
    child = ack_of(resp)
    assert child["venue_order_id"] != parent and child["state"] == "new"
    child_row = api.order(child["venue_order_id"])
    assert child_row["previous_order_id"] == parent and child_row["price"] == "79100.00"
    parent_row = api.order(parent)
    assert parent_row["status"] == "replaced" and parent_row["previous_order_id"] is None
    assert parse_order({"data": parent_row}).status is OrderState.replaced
    bal = api.balances()["USD"]
    assert Decimal(bal["reserved"]) == Decimal("79100.00") * Decimal("0.0002")
    assert [o["id"] for o in api.get("/api/1.0/orders/active").json()["data"]] == [
        child["venue_order_id"]
    ]
    # replacing a non-open order is refused; the parent cannot be replaced twice
    again = api.put(
        f"/api/1.0/orders/{parent}",
        {"client_order_id": "r-3", "base_size": "0.0001", "price": "79000.00"},
    )
    assert again.status_code == 400 and again.json()["message"] == "Order is not open"
    # a replace whose child would cross keeps the parent resting (ack rejected)
    crossing = api.put(
        f"/api/1.0/orders/{child['venue_order_id']}",
        {"client_order_id": "r-4", "base_size": "0.0001", "price": BEST_ASK,
         "execution_instructions": ["post_only"]},
    )  # fmt: skip
    assert ack_of(crossing)["state"] == "rejected"
    assert api.order(child["venue_order_id"])["status"] == "new"
    assert Decimal(api.balances()["USD"]["reserved"]) == Decimal("15.82")


def test_cancel_and_cancel_all_release_reservations(api: Api) -> None:
    a = ack_of(api.limit("k-1", "buy", "79000.00", "0.0001"))["venue_order_id"]
    b = ack_of(api.limit("k-2", "sell", "80000.00", "0.0002"))["venue_order_id"]
    bal = api.balances()
    assert bal["USD"]["reserved"] == "7.90" and bal["BTC"]["reserved"] == "0.00070000"
    resp = api.delete(f"/api/1.0/orders/{a}")
    assert resp.status_code == 200 and resp.json()["data"][0]["state"] == "cancelled"
    assert list(resp.json()) == ["data", "metadata"] and len(resp.json()["data"]) == 1
    assert api.balances()["USD"]["reserved"] == "0.00"
    assert api.delete(f"/api/1.0/orders/{a}").status_code == 400, "already cancelled"
    assert api.delete("/api/1.0/orders/does-not-exist").status_code == 404
    c = ack_of(api.limit("k-3", "buy", "79000.00", "0.0001"))["venue_order_id"]
    resp = api.delete("/api/1.0/orders")
    assert {row["venue_order_id"] for row in resp.json()["data"]} == {b, c}
    assert api.get("/api/1.0/orders/active").json()["data"] == []
    bal = api.balances()
    assert bal["USD"]["reserved"] == "0.00" and bal["BTC"]["reserved"] == "0.00050000"
    page = parse_orders_page(api.get("/api/1.0/orders/historical", "order_states=cancelled").json())
    assert {o.id for o in page.orders} == {a, b, c}


def test_market_buy_takes_at_the_ask_with_taker_fee(api: Api, clock: Clock) -> None:
    before = api.balances()
    ack = ack_of(api.market("m-1", "buy", base_size="0.0001"))
    assert ack["state"] == "filled"
    row = api.order(ack["venue_order_id"])
    assert row["type"] == "market" and row["time_in_force"] == "ioc" and row["price"] is None
    assert row["filled_quantity"] == "0.0001" and row["average_fill_price"] == BEST_ASK
    notional = Decimal(BEST_ASK) * Decimal("0.0001")
    fee = (notional * Decimal("0.0009")).quantize(Decimal("0.00000001"))
    assert Decimal(row["total_fee"]) == fee == Decimal("0.00716783")
    assert row["fee_currency"] == "USD"
    after = api.balances()
    assert (
        Decimal(after["USD"]["available"]) == Decimal(before["USD"]["available"]) - notional - fee
    )
    assert Decimal(after["BTC"]["available"]) == Decimal(before["BTC"]["available"]) + Decimal(
        "0.0001"
    )
    fills = api.get(f"/api/1.0/orders/fills/{ack['venue_order_id']}").json()
    assert list(fills["metadata"]) == ["timestamp"]
    (fill,) = fills["data"]
    assert list(fill) == ["tid", "oid", "p", "q", "s", "im", "tdt", "pdt", "aid", "pc", "qc", "ve"]
    assert fill["im"] is False and fill["p"] == BEST_ASK and fill["s"] == "buy"
    assert "fee" not in fill and len(fill["tid"]) == 32, "fees live on the order, not the fill"
    (parsed,) = parse_fills(fills)
    assert parsed.order_id == ack["venue_order_id"] and parsed.is_maker is False
    assert parsed.trade_id.replace("-", "") == fill["tid"]  # client re-dashes the 32-hex id
    private = api.get("/api/1.0/trades/private/BTC-USD").json()
    assert list(private["metadata"]) == ["timestamp", "next_cursor"]  # recorded key order
    page = parse_fills_page(private)
    assert len(page.fills) == 1 and page.next_cursor is None
    assert api.get("/api/1.0/trades/private/ETH-USD").json()["data"] == []


def test_market_sell_and_quote_sized_buy(api: Api) -> None:
    before = api.balances()
    ack = ack_of(api.market("m-2", "sell", base_size="0.0005"))
    row = api.order(ack["venue_order_id"])
    assert row["status"] == "filled" and Decimal(row["average_fill_price"]) == Decimal(BEST_BID)
    after = api.balances()
    proceeds = Decimal(BEST_BID) * Decimal("0.0005")
    fee = (proceeds * Decimal("0.0009")).quantize(Decimal("0.00000001"))
    assert (
        Decimal(after["USD"]["available"]) == Decimal(before["USD"]["available"]) + proceeds - fee
    )
    assert Decimal(after["BTC"]["available"]) == Decimal("0.0005")
    ack = ack_of(api.market("m-3", "buy", quote_size="10"))
    row = api.order(ack["venue_order_id"])
    assert row["amount"] == "10" and row["quantity"] is None and row["status"] == "filled"
    assert Decimal(row["filled_amount"]) <= Decimal("10")
    assert Decimal(row["filled_quantity"]) == (Decimal("10") / Decimal(BEST_ASK)).quantize(
        Decimal("0.00000001"), rounding="ROUND_FLOOR"
    )


def test_allow_taker_limit_executes_the_crossing_part_and_rests_the_rest(api: Api) -> None:
    ack = ack_of(api.limit("t-1", "buy", BEST_ASK, "0.0003", instructions=["allow_taker"]))
    assert ack["state"] == "filled"
    row = api.order(ack["venue_order_id"])
    assert row["filled_quantity"] == "0.0003" and Decimal(row["total_fee"]) > 0
    # the best ask level shows 0.77157511 BTC: more than that takes the level and rests the rest
    # (a fresh emulator: the earlier taker did not consume the displayed liquidity - static feed)
    ack = ack_of(api.limit("t-2", "sell", BEST_BID, "0.0009", instructions=["allow_taker"]))
    assert ack["state"] == "filled", "the bid shows 0.07715751, plenty for 0.0009"
    big = api.limit("t-3", "sell", "79628.02", "0.0001", instructions=[])
    assert ack_of(big)["state"] == "filled", "no post_only and no allow_taker: still a taker"
    bal = api.balances()
    assert bal["USD"]["reserved"] == "0.00" and bal["BTC"]["reserved"] == "0.00050000", (
        "taker executions consume the reservation they made; nothing is left reserved"
    )
    total_usd = Decimal(bal["USD"]["total"])
    fees = sum(
        Decimal(api.order(o["id"])["total_fee"])
        for o in api.get("/api/1.0/orders/historical").json()["data"]
    )
    bought = Decimal("0.0003") * Decimal(BEST_ASK)
    sold = Decimal("0.001") * Decimal(BEST_BID)
    assert total_usd == Decimal("500.00") - bought + sold - fees, "USD conserved minus fees"


def test_validation_and_funds(api: Api) -> None:
    big = api.limit("v-1", "buy", "79000.00", "1")
    assert big.status_code == 400 and big.json()["message"] == "Insufficient funds"
    assert api.balances()["USD"]["reserved"] == "0.00"
    tiny = api.limit("v-2", "buy", "79000.00", "0.000001")  # $0.079 < $0.10 min notional
    assert tiny.status_code == 400 and "minimum notional" in tiny.json()["message"]
    off_tick = api.limit("v-3", "buy", "79000.001", "0.0001")
    assert off_tick.status_code == 400 and "quote_step" in off_tick.json()["message"]
    unknown = api.limit("v-4", "buy", "1", "1", symbol="ETH-BTC")
    assert unknown.status_code == 400 and unknown.json()["message"] == "No such pair: ETH-BTC"
    assert api.post("/api/1.0/orders", {"client_order_id": "v-5"}).status_code == 400
    assert api.get("/api/1.0/orders/nope").status_code == 404
    assert api.get("/api/1.0/orders/fills/nope").status_code == 404
    assert api.market("v-6", "buy", base_size="1").json()["message"] == "Insufficient funds"
    nothing = api.limit("v-7", "sell", "80000.00", "0.5")  # only 0.001 BTC available
    assert nothing.status_code == 400 and nothing.json()["message"] == "Insufficient funds"


def test_time_in_force_and_unknown_configuration_keys_are_refused(api: Api) -> None:
    """Measured: time_in_force cannot be set (limit = gtc, market = ioc). Known positive first:
    the same bodies without the extra key are accepted."""
    limit_cfg = {
        "base_size": "0.0001",
        "price": "79000.00",
        "execution_instructions": ["post_only"],
    }
    good_limit: dict[str, Any] = {
        "client_order_id": "tif-ok",
        "symbol": "BTC-USD",
        "side": "buy",
        "order_configuration": {"limit": limit_cfg},
    }
    assert ack_of(api.post("/api/1.0/orders", good_limit))["state"] == "new"
    good_market: dict[str, Any] = {
        "client_order_id": "tif-ok-m",
        "symbol": "BTC-USD",
        "side": "buy",
        "order_configuration": {"market": {"base_size": "0.0001"}},
    }
    assert ack_of(api.post("/api/1.0/orders", good_market))["state"] == "filled"
    for body, kind, extra in (
        (good_limit, "limit", {"time_in_force": "ioc"}),
        (good_limit, "limit", {"tif": "gtc"}),
        (good_market, "market", {"time_in_force": "gtc"}),
    ):
        bad = {**body, "client_order_id": f"tif-{kind}-{next(iter(extra))}"}
        bad["order_configuration"] = {kind: {**body["order_configuration"][kind], **extra}}
        resp = api.post("/api/1.0/orders", bad)
        assert resp.status_code == 400, resp.text
        assert (
            resp.json()["message"]
            == f"Unknown order_configuration.{kind} field: {next(iter(extra))}"
        )
        assert list(resp.json()) == ["message", "error_id", "timestamp"]
    active = api.get("/api/1.0/orders/active").json()["data"]
    assert [o["client_order_id"] for o in active] == ["tif-ok"], "nothing else was created"


def test_duplicate_client_order_id(
    api: Api, config: EmulatorConfig, private_key: Ed25519PrivateKey, clock: Clock
) -> None:
    ack_of(api.limit("dup", "buy", "79000.00", "0.0001"))
    resp = api.limit("dup", "buy", "79000.00", "0.0001")
    assert resp.status_code == 409 and resp.json()["message"] == "Duplicate client_order_id"
    assert api.get("/_admin/state").json()["engine"]["placements"] == 2, (
        "the duplicate consumed a placement"
    )
    cfg = EmulatorConfig(
        **{**config.__dict__, "engine": EngineConfig(duplicate_client_order_id="accept")}
    )
    with TestClient(create_app(cfg)) as c:
        lax = Api(c, private_key, clock)
        ack_of(lax.limit("dup", "buy", "79000.00", "0.0001"))
        assert ack_of(lax.limit("dup", "buy", "79000.00", "0.0001"))["state"] == "new"


def test_historical_pagination_cursor(api: Api, clock: Clock) -> None:
    ids = []
    for i in range(3):
        clock.now_ms += 10
        oid = ack_of(api.limit(f"h-{i}", "buy", "79000.00", "0.0001"))["venue_order_id"]
        api.delete(f"/api/1.0/orders/{oid}")
        ids.append(oid)
    first = api.get("/api/1.0/orders/historical", "limit=2").json()
    assert [o["id"] for o in first["data"]] == ids[::-1][:2]  # newest first
    assert first["metadata"]["next_cursor"]
    second = api.get(
        "/api/1.0/orders/historical", f"limit=2&cursor={first['metadata']['next_cursor']}"
    ).json()
    assert [o["id"] for o in second["data"]] == [ids[0]] and second["metadata"]["next_cursor"] == ""
    assert api.get("/api/1.0/orders/historical", "cursor=%21%21").status_code == 400
    window = api.get(
        "/api/1.0/orders/historical", f"start_date={clock.now_ms}&end_date={clock.now_ms + 1}"
    )
    assert [o["id"] for o in window.json()["data"]] == [ids[2]]


def test_ids_are_deterministic_per_seed(
    config: EmulatorConfig, private_key: Ed25519PrivateKey, clock: Clock
) -> None:
    def run(seed: int) -> tuple[str, str]:
        cfg = EmulatorConfig(**{**config.__dict__, "engine": EngineConfig(seed=seed)})
        with TestClient(create_app(cfg)) as c:
            api = Api(c, private_key, clock)
            oid = ack_of(api.market("d-1", "buy", base_size="0.0001"))["venue_order_id"]
            tid = api.get(f"/api/1.0/orders/fills/{oid}").json()["data"][0]["tid"]
            return oid, tid

    assert run(7) == run(7)
    assert run(7) != run(8)


def test_resting_sell_is_left_alone_by_a_normal_book_and_filled_when_a_bid_crosses(
    client: TestClient, api: Api
) -> None:
    """Negative control first: a book whose best bid stays UNDER our ask (the normal case) must
    not fill a resting sell; a bid at/through it fills it and settles through the ledger."""
    oid = ack_of(api.limit("s-1", "sell", "79700.00", "0.0002"))["venue_order_id"]
    before = api.balances()
    assert before["BTC"]["reserved"] == "0.00070000" and before["USD"]["available"] == "500.00"
    push = client.post(
        "/_admin/feed",
        json={"symbol": "BTC-USD", "bids": [["79650.00", "1", 1]], "asks": [["79660.00", "1", 1]]},
    )
    assert push.json()["fills"] == 0, "bid under our ask: nothing"
    push = client.post(
        "/_admin/feed",
        json={"symbol": "BTC-USD", "bids": [["79699.99", "1", 1]], "asks": [["79710.00", "1", 1]]},
    )
    assert push.json()["fills"] == 0, "one tick under our ask: still nothing"
    assert api.order(oid)["status"] == "new" and api.balances() == before
    push = client.post(
        "/_admin/feed",
        json={"symbol": "BTC-USD", "bids": [["79700.00", "1", 1]], "asks": [["79710.00", "1", 1]]},
    )
    assert push.json()["fills"] == 1, "a bid AT our ask crosses us"
    row = api.order(oid)
    assert row["status"] == "filled" and row["filled_quantity"] == "0.0002"
    assert Decimal(row["average_fill_price"]) == Decimal("79700.00"), "maker: at OUR price"
    after = api.balances()
    assert after["BTC"]["reserved"] == "0.00050000"
    assert Decimal(after["USD"]["available"]) == Decimal("500.00") + Decimal("79700.00") * Decimal(
        "0.0002"
    )
    models = client.get("/_admin/state").json()["engine"]["fill_models"]["models"]
    assert {m["fills"] for m in models.values()} == {1}, "every model agrees on the crossing"


def test_resting_order_fills_from_pushed_prints_and_books(
    client: TestClient, api: Api, clock: Clock
) -> None:
    """Queue model (default): a print THROUGH our price fills us for its quantity, a book that
    crosses our price fills the remainder; balances settle from ``reserved``."""
    oid = ack_of(api.limit("f-1", "buy", "79600.00", "0.0001"))["venue_order_id"]
    push = client.post(
        "/_admin/feed",
        json={
            "symbol": "BTC-USD",
            "trades": [
                {"id": "p-1", "price": "79600.00", "quantity": "0.00003", "side": "sell"},
                {"id": "p-2", "price": "79599.99", "quantity": "0.00004", "side": "sell"},
            ],
        },
    )  # fmt: skip
    assert push.status_code == 200 and push.json()["fills"] == 2, (
        "nobody was displayed at 79600.00, so the at-price print fills us too"
    )
    row = api.order(oid)
    assert row["status"] == "partially_filled" and row["filled_quantity"] == "0.00007"
    assert row["total_fee"] == "0"
    bal = api.balances()
    assert Decimal(bal["BTC"]["available"]) == Decimal("0.00107")
    assert Decimal(bal["USD"]["reserved"]) == Decimal("79600.00") * Decimal("0.00003")
    push = client.post(
        "/_admin/feed",
        json={"symbol": "BTC-USD", "bids": [["79590.00", "1", 1]], "asks": [["79600.00", "1", 1]]},
    )
    assert push.json()["fills"] == 1
    row = api.order(oid)
    assert row["status"] == "filled" and row["leaves_quantity"] == "0"
    assert api.balances()["USD"]["reserved"] == "0.00"
    fills = api.get(f"/api/1.0/orders/fills/{oid}").json()["data"]
    assert [f["q"] for f in fills] == ["0.00003", "0.00004", "0.00003"]
    assert all(f["im"] for f in fills)
    private = api.get("/api/1.0/trades/private/BTC-USD", "limit=1").json()
    assert len(private["data"]) == 1 and private["metadata"]["next_cursor"]
    seen, cursor = [private["data"][0]["tid"]], private["metadata"]["next_cursor"]
    while cursor:
        page = api.get("/api/1.0/trades/private/BTC-USD", f"limit=1&cursor={cursor}").json()
        seen.extend(f["tid"] for f in page["data"])
        cursor = page["metadata"]["next_cursor"]
    assert len(seen) == len(set(seen)) == 3, "the cursor walk is complete and gap-free"
    state = client.get("/_admin/state").json()["engine"]["fill_models"]
    assert state["active"] == "queue" and state["models"]["queue"]["fills"] == 3
    assert {m for m in state["models"]} == {"trade_through", "queue", "intensity", "predatory"}
