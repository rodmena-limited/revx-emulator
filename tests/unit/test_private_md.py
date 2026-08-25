"""Authenticated market data: abbreviated wire shapes, cursors, candles, tickers - and the
crypto-trader recorder's AUTH-mode calls (order_book limit=25, trades_all, tickers, candles)."""

from __future__ import annotations

import base64
import uuid
from decimal import Decimal

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from revx_client.models.market import (
    Side,
    parse_candles,
    parse_order_book,
    parse_tickers,
    parse_trades_page,
)

from tests.conftest import FROZEN_NOW_MS, Clock, fixture_json
from tests.unit.helpers import Api

# Key order comes from the RECORDINGS, not from a hand-typed convention.
LEVEL_KEYS = list(fixture_json("revx_client/auth_order_book.json")["data"]["asks"][0])
TRADE_KEYS = list(fixture_json("revx_client/auth_trades.json")["data"][0])
assert LEVEL_KEYS[:3] == ["aid", "anm", "s"] and TRADE_KEYS[-2:] == ["tid", "s"]


@pytest.fixture
def api(client: TestClient, private_key: Ed25519PrivateKey, clock: Clock) -> Api:
    return Api(client, private_key, clock)


def test_auth_book_is_abbreviated_without_region(api: Api) -> None:
    resp = api.get("/api/1.0/order-book/BTC-USD", "limit=3")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert list(body) == ["data", "metadata"] and list(body["data"]) == ["asks", "bids"]
    assert body["metadata"] == {"timestamp": FROZEN_NOW_MS}, "no region on the auth book"
    assert len(body["data"]["asks"]) == 3 and len(body["data"]["bids"]) == 3
    for row in body["data"]["asks"] + body["data"]["bids"]:
        assert list(row) == LEVEL_KEYS
        assert isinstance(row["no"], str) and isinstance(row["pdt"], int)
        assert row["aid"] == "BTC" and row["pc"] == "USD" and row["anm"] == "Bitcoin"
    assert {r["s"] for r in body["data"]["bids"]} == {"BUYI"}
    assert {r["s"] for r in body["data"]["asks"]} == {"SELL"}
    public = fixture_json("ob_btc.json")["data"]
    assert [r["p"] for r in body["data"]["asks"]] == [lv["price"] for lv in public["asks"][-3:]]
    assert [r["p"] for r in body["data"]["bids"]] == [lv["price"] for lv in public["bids"][:3]]
    book = parse_order_book(body, symbol="BTC/USD")  # revx-client, unchanged
    assert book.region is None and book.best_bid is not None and book.best_ask is not None
    assert book.best_bid.price == Decimal("79628.02") and book.best_ask.price == Decimal("79642.55")
    assert all(lv.side is Side.buy for lv in book.bids) and book.best_ask.count == 2
    assert api.get("/api/1.0/order-book/ETH-BTC").status_code == 400
    assert api.get("/api/1.0/order-book/BTC-USD", "limit=0").status_code == 400
    assert len(api.get("/api/1.0/order-book/BTC-USD", "limit=25").json()["data"]["bids"]) == 25


def test_auth_trades_are_abbreviated_with_hex_ids_and_cursor(api: Api) -> None:
    recorded = fixture_json("trades_btc.json")["data"]
    resp = api.get("/api/1.0/trades/all/BTC-USD", "limit=5")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert list(body["metadata"]) == ["timestamp", "next_cursor"]
    rows = body["data"]
    assert len(rows) == 5
    for row, public in zip(rows, recorded[:5], strict=True):
        assert list(row) == TRADE_KEYS
        assert row["tid"] == public["id"].replace("-", "") and len(row["tid"]) == 32
        assert row["tdt"] == row["pdt"] == public["timestamp"]
        assert row["p"] == public["price"] and row["q"] == public["quantity"]
        assert row["s"] == public["side"] and row["s"].islower()
    cursor = body["metadata"]["next_cursor"]
    decoded = base64.b64decode(cursor).decode()
    assert decoded == f"date={recorded[4]['timestamp']};id={recorded[4]['id']}", (
        "the cursor names the dashed id, as the venue does on both endpoints"
    )
    page = parse_trades_page(body, symbol="BTC/USD")
    assert [t.id for t in page.trades] == [p["id"] for p in recorded[:5]]
    assert page.region is None and page.next_cursor == cursor
    nxt = api.get("/api/1.0/trades/all/BTC-USD", f"limit=5&cursor={cursor}").json()["data"]
    assert [r["tid"] for r in nxt] == [p["id"].replace("-", "") for p in recorded[5:10]]
    start, end = recorded[20]["timestamp"], recorded[10]["timestamp"]
    window = api.get("/api/1.0/trades/all/BTC-USD", f"start_date={start}&end_date={end}").json()
    assert [r["tdt"] for r in window["data"]] == [
        p["timestamp"] for p in recorded if start <= p["timestamp"] < end
    ]
    assert window["metadata"]["next_cursor"] == "", "a partial page ends with the '' sentinel"
    assert api.get("/api/1.0/trades/all/BTC-USD", "cursor=%21").status_code == 400


def test_auth_tickers_have_no_region(api: Api) -> None:
    body = api.get("/api/1.0/tickers", "symbols=BTC-USD,ETH-USD").json()
    assert list(body["metadata"]) == ["timestamp"]
    recorded = fixture_json("revx_client/auth_tickers.json")["data"][0]
    assert [list(r) for r in body["data"]] == [list(recorded)] * 2
    assert "region" not in body["data"][0] and body["data"][0]["quote_volume_24h"] == ""
    rows = parse_tickers(body)
    assert [t.symbol for t in rows] == ["BTC/USD", "ETH/USD"] and rows[0].region is None
    assert rows[0].bid == Decimal("79628.02") and rows[0].quote_volume_24h is None
    recorded = fixture_json("tickers.json")  # the venue's 400 for ?symbols=ETH-BTC
    for query in ("symbols=ETH-BTC", "symbols=BTC-USD,ETH-BTC"):
        resp = api.get("/api/1.0/tickers", query)
        assert resp.status_code == 400, "an unknown symbol is not silently dropped"
        assert resp.json()["message"] == recorded["message"] == "No such pair: ETH-BTC"


def test_auth_candles_limit_rule_and_flat_gaps(api: Api) -> None:
    tape = fixture_json("trades_btc.json")["data"]
    since = tape[-1]["timestamp"] - tape[-1]["timestamp"] % 60_000
    until = tape[0]["timestamp"] + 60_000
    body = api.get("/api/1.0/candles/BTC-USD", f"interval=1&since={since}&until={until}").json()
    assert list(body["metadata"]) == ["timestamp"]
    candles = parse_candles(body)
    starts = [c.start for c in candles]
    assert starts == list(range(starts[0], starts[-1] + 1, 60_000)), "no gaps"
    recorded = fixture_json("revx_client/auth_candles.json")["data"]
    assert [list(r) for r in body["data"][:1]] == [list(recorded[0])]
    flat = [r for r in body["data"] if r["volume"] == "0.00000000"]
    assert flat and all(r["open"] == r["high"] == r["low"] == r["close"] for r in flat)
    assert sum(c.volume for c in candles) == sum(Decimal(t["quantity"]) for t in tape)
    over = api.get(
        "/api/1.0/candles/BTC-USD", f"interval=1&since={until - 1001 * 60_000}&until={until}"
    )
    assert over.status_code == 400
    assert over.json()["message"] == "Lookup window interval exceeds the limit of 1000 candles"
    exact = api.get(
        "/api/1.0/candles/BTC-USD", f"interval=1&since={until - 1000 * 60_000}&until={until}"
    )
    assert exact.status_code == 200


def test_one_minute_history_is_rolling_30_days(api: Api, clock: Clock) -> None:
    tape = fixture_json("trades_btc.json")["data"]
    since = tape[-1]["timestamp"] - tape[-1]["timestamp"] % 60_000
    until = tape[0]["timestamp"] + 60_000
    query = f"interval=1&since={since}&until={until}"
    assert api.get("/api/1.0/candles/BTC-USD", query).json()["data"]
    clock.now_ms += 31 * 86_400_000  # the tape is now 31 days old
    assert api.get("/api/1.0/candles/BTC-USD", query).json()["data"] == [], "1-m history gone"
    hourly = api.get("/api/1.0/candles/BTC-USD", f"interval=60&since={since}&until={until}")
    assert hourly.json()["data"], "1-h history is deeper"


def test_public_cursor_walk_without_start_ends_after_24h(client: TestClient, clock: Clock) -> None:
    tape = fixture_json("trades_btc.json")["data"]
    first = client.get("/api/1.0/public/trades/all", params={"symbol": "BTC-USD", "limit": 100})
    cursor = first.json()["metadata"]["next_cursor"]
    walk = client.get("/api/1.0/public/trades/all", params={"symbol": "BTC-USD", "cursor": cursor})
    assert len(walk.json()["data"]) == 100, "known positive: inside 24 h the walk continues"
    clock.now_ms = tape[50]["timestamp"] + 86_400_000  # rows 51.. are now older than a day
    walk = client.get("/api/1.0/public/trades/all", params={"symbol": "BTC-USD", "cursor": cursor})
    assert walk.json()["data"] == [] and walk.json()["metadata"]["next_cursor"] == ""
    explicit = client.get(
        "/api/1.0/public/trades/all",
        params={"symbol": "BTC-USD", "cursor": cursor, "start_date": tape[-1]["timestamp"]},
    )
    assert len(explicit.json()["data"]) == 100, "an explicit window is not cut"


def test_auth_market_data_is_the_account_ladder_the_engine_matches_on(
    client: TestClient, api: Api
) -> None:
    """Measured: the UK account's /1.0 book == public region=UK. After a UK-tagged feed update
    the auth book, the public UK book and the engine's matching snapshot MUST agree; an
    EEA-tagged update (once UK has its own feed) moves neither the auth book nor the engine."""

    def push(region: str, bid: str, ask: str) -> None:
        body = {
            "symbol": "BTC-USD",
            "region": region,
            "bids": [[bid, "1", 1]],
            "asks": [[ask, "1", 1]],
        }
        assert client.post("/_admin/feed", json=body).status_code == 200

    def tops() -> dict[str, tuple[str, str]]:
        auth = api.get("/api/1.0/order-book/BTC-USD").json()["data"]
        uk = client.get("/api/2.0/public/order-book/BTC-USD", params={"region": "UK"}).json()[
            "data"
        ]
        eea = client.get("/api/2.0/public/order-book/BTC-USD", params={"region": "EEA"}).json()
        state = client.get("/_admin/state").json()["market"]["symbols"]["BTC/USD"]["account"]
        auth_tk = api.get("/api/1.0/tickers", "symbols=BTC-USD").json()["data"][0]
        uk_tk = client.get("/api/1.0/public/tickers", params={"symbols": "BTC-USD", "region": "UK"})
        return {
            "auth": (auth["bids"][0]["p"], auth["asks"][-1]["p"]),
            "uk": (uk["bids"][0]["price"], uk["asks"][-1]["price"]),
            "eea": (eea["data"]["bids"][0]["price"], eea["data"]["asks"][-1]["price"]),
            "engine": (state["best_bid"], state["best_ask"]),
            "auth_ticker": (auth_tk["bid"], auth_tk["ask"]),
            "uk_ticker": (uk_tk.json()["data"][0]["bid"], uk_tk.json()["data"][0]["ask"]),
        }

    assert client.get("/_admin/state").json()["config"]["account_region"] == "UK"
    push("UK", "90000.00", "90001.00")
    t = tops()
    assert t["auth"] == t["uk"] == t["engine"] == ("90000.00", "90001.00")
    assert t["auth_ticker"] == t["uk_ticker"] == ("90000.00", "90001.00")
    assert t["eea"] == ("90000.00", "90001.00"), "EEA had no feed of its own: mirrored, not stale"
    push("EEA", "80000.00", "80001.00")
    t = tops()
    assert t["eea"] == ("80000.00", "80001.00")
    assert t["auth"] == t["uk"] == t["engine"] == t["auth_ticker"] == ("90000.00", "90001.00"), (
        "an EEA-tagged update must not move the account ladder (negative control)"
    )
    # the ladder the engine matched on is the one the auth book showed: a post-only bid AT the
    # UK ask is rejected as crossing even though it would rest on the EEA book
    ack = api.limit("rg-1", "buy", "90001.00", "0.0001").json()["data"][0]
    assert ack["state"] == "rejected"
    ack = api.limit("rg-2", "buy", "80001.00", "0.0001").json()["data"][0]
    assert ack["state"] == "new", "below the UK ask: rests (would cross the EEA book)"


def test_trade_ids_round_trip_between_shapes(api: Api) -> None:
    row = api.get("/api/1.0/trades/all/BTC-USD", "limit=1").json()["data"][0]
    assert str(uuid.UUID(hex=row["tid"])) == fixture_json("trades_btc.json")["data"][0]["id"]
