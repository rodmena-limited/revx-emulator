"""Public endpoints reproduce the venue's recorded bytes (tests/fixtures are the oracle)."""

from __future__ import annotations

import json
import uuid
from decimal import ROUND_HALF_UP, Decimal

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FROZEN_NOW_MS, fixture_bytes, fixture_json

BOOK = "/api/2.0/public/order-book/{}"
TRADES = "/api/1.0/public/trades/all"


def data_bytes(raw: bytes) -> bytes:
    """Everything before ``,"metadata"`` — the venue data section, byte for byte."""
    head, sep, _ = raw.partition(b',"metadata"')
    assert sep, "response has no metadata section"
    return head


def test_pairs_bytes_identical(client: TestClient) -> None:
    resp = client.get("/api/1.0/public/configuration/pairs")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/json"
    assert resp.content == fixture_bytes("pairs.json")
    assert resp.json()["BTC/USD"] == {
        "base": "BTC",
        "quote": "USD",
        "base_step": "0.00000001",
        "quote_step": "0.01",
        "min_order_size": "0.00000001",
        "max_order_size": "200",
        "min_order_size_quote": "0.1",
        "max_order_size_quote": "10000000",
        "status": "active",
        "slippage": 5,
    }
    assert "ETH/BTC" not in resp.json(), "the venue has no ETH/BTC pair"


@pytest.mark.parametrize(
    ("symbol", "fixture"), [("BTC-USD", "ob_btc.json"), ("ETH-USD", "ob_eth.json")]
)
def test_order_book_data_bytes_identical(client: TestClient, symbol: str, fixture: str) -> None:
    raw = fixture_bytes(fixture)
    resp = client.get(BOOK.format(symbol), params={"limit": 25})
    assert resp.status_code == 200
    assert data_bytes(resp.content) == data_bytes(raw)
    body, recorded = resp.json(), json.loads(raw)
    assert list(body) == ["data", "metadata"]
    assert list(body["data"]) == ["asks", "bids"]
    assert body["metadata"]["region"] == recorded["metadata"]["region"] == "EEA"
    assert body["metadata"]["timestamp"] == FROZEN_NOW_MS
    asks = [Decimal(level["price"]) for level in body["data"]["asks"]]
    assert asks == sorted(asks, reverse=True), "asks arrive DESCENDING, as the venue sends them"
    # negative control: the byte comparison is sensitive to content
    smaller = client.get(BOOK.format(symbol), params={"limit": 5})
    assert data_bytes(smaller.content) != data_bytes(raw)


def test_order_book_limit_keeps_best_levels(client: TestClient) -> None:
    full = client.get(BOOK.format("BTC-USD")).json()["data"]
    top = client.get(BOOK.format("BTC-USD"), params={"limit": 3}).json()["data"]
    assert top["bids"] == full["bids"][:3]
    assert top["asks"] == full["asks"][-3:]
    best_ask = min(Decimal(level["price"]) for level in full["asks"])
    assert Decimal(top["asks"][-1]["price"]) == best_ask == Decimal("79642.55")
    assert Decimal(top["bids"][0]["price"]) == Decimal("79628.02")
    assert client.get(BOOK.format("BTC-USD"), params={"limit": 0}).status_code == 400


@pytest.mark.parametrize(("region", "expected"), [("UK", "UK"), ("EEA", "EEA"), (None, "EEA")])
def test_region_echo(client: TestClient, region: str | None, expected: str) -> None:
    params = {} if region is None else {"region": region}
    body = client.get(BOOK.format("BTC-USD"), params=params).json()
    assert body["metadata"]["region"] == expected
    assert body["metadata"]["region"] != ("EEA" if expected == "UK" else "UK")


def test_region_invalid_is_venue_shaped_400(client: TestClient) -> None:
    resp = client.get(BOOK.format("BTC-USD"), params={"region": "US"})
    assert resp.status_code == 400
    assert list(resp.json()) == ["message", "error_id", "timestamp"]


def test_unknown_pair_matches_recorded_error(client: TestClient) -> None:
    recorded = fixture_json("tickers.json")  # the real 400 body for ETH-BTC
    resp = client.get(BOOK.format("ETH-BTC"))
    assert resp.status_code == 400
    body = resp.json()
    assert body["message"] == recorded["message"] == "No such pair: ETH-BTC"
    assert list(body) == list(recorded) == ["message", "error_id", "timestamp"]
    uuid.UUID(body["error_id"])
    assert body["timestamp"] == FROZEN_NOW_MS
    # known positive for the negative claim: a real pair does not trigger it
    assert client.get(BOOK.format("BTC-USD")).status_code == 200
    # the same error on the other public routes
    assert client.get(TRADES, params={"symbol": "ETH-BTC"}).json()["message"] == recorded["message"]
    assert client.get("/api/1.0/public/candles/ETH-BTC").json()["message"] == recorded["message"]


@pytest.mark.parametrize(
    ("symbol", "fixture"), [("BTC-USD", "trades_btc.json"), ("ETH-USD", "trades_eth.json")]
)
def test_trades_page_and_cursor_identical(client: TestClient, symbol: str, fixture: str) -> None:
    raw = fixture_bytes(fixture)
    recorded = json.loads(raw)
    resp = client.get(TRADES, params={"symbol": symbol, "limit": 200})
    assert resp.status_code == 200
    assert data_bytes(resp.content) == data_bytes(raw)
    meta = resp.json()["metadata"]
    assert list(meta) == ["timestamp", "next_cursor"]
    assert meta["next_cursor"] == recorded["metadata"]["next_cursor"], (
        "cursor encoding must match the venue's"
    )
    assert resp.json()["data"][0]["symbol"] == symbol.replace("-", "/")


def test_trades_pagination_is_continuous(client: TestClient) -> None:
    recorded = fixture_json("trades_btc.json")["data"]
    first = client.get(TRADES, params={"symbol": "BTC-USD", "limit": 150}).json()
    assert len(first["data"]) == 150 and "next_cursor" in first["metadata"]
    second = client.get(
        TRADES,
        params={"symbol": "BTC-USD", "limit": 150, "cursor": first["metadata"]["next_cursor"]},
    ).json()
    assert len(second["data"]) == 50
    assert second["metadata"]["next_cursor"] == "", "a partial page ends with the '' sentinel"
    assert first["data"] + second["data"] == recorded
    assert (
        client.get(TRADES, params={"symbol": "BTC-USD", "cursor": "not-base64!"}).status_code == 400
    )
    assert client.get(TRADES).status_code == 400, "symbol is required"


def test_trades_date_window_is_half_open(client: TestClient) -> None:
    """Measured 2026-08-25: explicit windows are [start, end)."""
    recorded = fixture_json("trades_btc.json")["data"]
    start, end = recorded[20]["timestamp"], recorded[10]["timestamp"]
    rows = client.get(
        TRADES, params={"symbol": "BTC-USD", "start_date": start, "end_date": end}
    ).json()["data"]
    assert rows == [t for t in recorded if start <= t["timestamp"] < end]
    assert rows[-1] == recorded[20] and recorded[10] not in rows
    assert recorded[11] in rows  # known positive: the row just inside the window is there


def test_tickers_are_consistent_with_book_and_tape(client: TestClient) -> None:
    resp = client.get("/api/1.0/public/tickers", params={"region": "UK"})
    assert resp.status_code == 200
    body = resp.json()
    recorded_meta = fixture_json("revx_client/tickers_uk.json")["metadata"]
    assert body["metadata"].keys() == recorded_meta.keys() == {"timestamp"}, (
        "the region is echoed per row, never in metadata (recorded tickers_uk.json)"
    )
    assert body["metadata"] == {"timestamp": FROZEN_NOW_MS}
    rows = {row["symbol"]: row for row in body["data"]}
    assert set(rows) == {"BTC/USD", "ETH/USD"}
    btc = rows["BTC/USD"]
    recorded_row = fixture_json("revx_client/tickers_uk.json")["data"][0]  # the venue's keys
    assert (
        list(btc)
        == list(recorded_row)
        == [
            "symbol",
            "bid",
            "ask",
            "mid",
            "last_price",
            "low_24h",
            "high_24h",
            "price_change_24h",
            "volume_24h",
            "quote_volume_24h",
            "region",
        ]
    )
    assert btc["quote_volume_24h"] == recorded_row["quote_volume_24h"] == ""
    assert btc["region"] == "UK"
    book = fixture_json("ob_btc.json")["data"]
    assert Decimal(btc["bid"]) == Decimal(book["bids"][0]["price"])
    assert Decimal(btc["ask"]) == min(Decimal(level["price"]) for level in book["asks"])
    half_tick = (Decimal(btc["bid"]) + Decimal(btc["ask"])) / 2  # 79635.285: needs a rounding rule
    assert Decimal(btc["mid"]) == half_tick.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    assert Decimal(btc["mid"]) == Decimal("79635.29")
    tape = fixture_json("trades_btc.json")["data"]
    assert Decimal(btc["last_price"]) == Decimal(tape[0]["price"])
    assert Decimal(btc["volume_24h"]) == sum(Decimal(t["quantity"]) for t in tape)
    only_eth = client.get("/api/1.0/public/tickers", params={"symbols": "ETH-USD"}).json()["data"]
    assert [row["symbol"] for row in only_eth] == ["ETH/USD"]
    recorded_400 = fixture_json("tickers.json")  # GET /1.0/public/tickers?symbols=ETH-BTC
    for symbols in ("ETH-BTC", "ETH-USD,ETH-BTC"):
        resp = client.get("/api/1.0/public/tickers", params={"symbols": symbols, "region": "UK"})
        assert resp.status_code == 400, "recorded: an unknown symbol is 400, not filtered out"
        assert resp.json()["message"] == recorded_400["message"] == "No such pair: ETH-BTC"
        assert list(resp.json()) == list(recorded_400)


def test_currencies_cover_every_pair(client: TestClient) -> None:
    currencies = client.get("/api/1.0/public/configuration/currencies").json()
    pairs = fixture_json("pairs.json")
    assert currencies["BTC"] == {
        "symbol": "BTC",
        "name": "Bitcoin",
        "scale": 8,
        "asset_type": "crypto",
        "status": "active",
    }
    assert currencies["USD"]["asset_type"] == "fiat"
    assert {p["base"] for p in pairs.values()} | {p["quote"] for p in pairs.values()} <= set(
        currencies
    )


def test_malformed_parameter_is_venue_shaped_400_not_422(client: TestClient) -> None:
    resp = client.get(BOOK.format("BTC-USD"), params={"limit": "abc"})
    assert resp.status_code == 400
    assert list(resp.json()) == ["message", "error_id", "timestamp"]
    assert "limit" in resp.json()["message"]
