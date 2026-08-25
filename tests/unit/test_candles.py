"""Candles: the measured 1000-candle window cap (exact body) and OHLCV aggregation correctness."""

from __future__ import annotations

from decimal import Decimal
from itertools import pairwise

from fastapi.testclient import TestClient

from revx_emulator.candles import Window, build_candles
from tests.conftest import FROZEN_NOW_MS, fixture_json

CANDLES = "/api/1.0/public/candles/{}"
MINUTE = 60_000


def test_window_of_exactly_1000_candles_is_accepted(client: TestClient) -> None:
    resp = client.get(
        CANDLES.format("BTC-USD"),
        params={
            "interval": 1,
            "since": FROZEN_NOW_MS - 1000 * MINUTE,
            "until": FROZEN_NOW_MS,
            "region": "UK",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert list(body) == ["data", "metadata"]
    assert body["metadata"] == {"region": "UK", "timestamp": FROZEN_NOW_MS}
    assert body["data"], "the recorded tape falls inside this window, so candles must be present"


def test_window_over_1000_candles_matches_recorded_error(client: TestClient) -> None:
    recorded = fixture_json("candles_btc.json")
    resp = client.get(
        CANDLES.format("BTC-USD"),
        params={"interval": 1, "since": FROZEN_NOW_MS - 1001 * MINUTE, "until": FROZEN_NOW_MS},
    )
    assert resp.status_code == 400
    body = resp.json()
    assert body["message"] == recorded["message"]
    assert body["message"] == "Lookup window interval exceeds the limit of 1000 candles"
    assert list(body) == list(recorded) == ["message", "error_id", "timestamp"]
    # the cap scales with the interval: 1001 five-minute candles is rejected, 1000 is not
    five = {"interval": 5, "since": FROZEN_NOW_MS - 1001 * 5 * MINUTE, "until": FROZEN_NOW_MS}
    assert client.get(CANDLES.format("BTC-USD"), params=five).status_code == 400
    five["since"] += 5 * MINUTE
    assert client.get(CANDLES.format("BTC-USD"), params=five).status_code == 200


def test_invalid_interval_and_window(client: TestClient) -> None:
    assert client.get(CANDLES.format("BTC-USD"), params={"interval": 0}).status_code == 400
    assert (
        client.get(CANDLES.format("BTC-USD"), params={"since": 10, "until": 10}).status_code == 400
    )
    assert client.get(CANDLES.format("BTC-USD"), params={"interval": "x"}).status_code == 400


def test_aggregation_known_values() -> None:
    window = Window(interval_ms=MINUTE, since_ms=1_000_000, until_ms=1_000_000 + 3 * MINUTE)
    tape = [  # newest first, as the venue sends it
        {
            "id": "e",
            "timestamp": 1_000_000 + 3 * MINUTE,
            "price": "999",
            "quantity": "1",
        },  # == until: excluded
        {"id": "d", "timestamp": 1_000_000 + 2 * MINUTE + 5, "price": "12.5", "quantity": "0.5"},
        {"id": "c", "timestamp": 1_000_000 + 59_999, "price": "9.75", "quantity": "0.25"},
        {"id": "b", "timestamp": 1_000_000 + 30_000, "price": "11", "quantity": "0.00000001"},
        {"id": "a", "timestamp": 1_000_000, "price": "10", "quantity": "2"},  # == since: included
        {
            "id": "z",
            "timestamp": 999_999,
            "price": "1",
            "quantity": "100",
        },  # before since: excluded
    ]
    rows = build_candles(tape, window)
    assert rows == [
        {
            "start": 1_000_000,
            "open": "10",
            "high": "11",
            "low": "9.75",
            "close": "9.75",
            "volume": "2.25000001",
        },
        {  # recorded shape: an empty bucket after the first trade is a flat candle
            "start": 1_000_000 + MINUTE,
            "open": "9.75",
            "high": "9.75",
            "low": "9.75",
            "close": "9.75",
            "volume": "0.00000000",
        },
        {
            "start": 1_000_000 + 2 * MINUTE,
            "open": "12.5",
            "high": "12.5",
            "low": "12.5",
            "close": "12.5",
            "volume": "0.5",
        },
    ]
    assert all(
        isinstance(r[k], str) for r in rows for k in ("open", "high", "low", "close", "volume")
    )
    assert build_candles([], window) == []


def test_candles_from_recorded_tape_conserve_volume(client: TestClient) -> None:
    tape = fixture_json("trades_btc.json")["data"]
    oldest, newest = tape[-1]["timestamp"], tape[0]["timestamp"]
    resp = client.get(
        CANDLES.format("BTC-USD"), params={"interval": 5, "since": oldest, "until": newest + 1}
    )
    rows = resp.json()["data"]
    assert sum(Decimal(r["volume"]) for r in rows) == sum(Decimal(t["quantity"]) for t in tape)
    starts = [r["start"] for r in rows]
    assert starts == sorted(starts) and 0 < len(rows) <= (newest - oldest) // (5 * MINUTE) + 1
    assert all(b - a == 5 * MINUTE for a, b in pairwise(starts)), (
        "no gaps: empty buckets are flat candles"
    )
    # the tape is newest first; same-millisecond prints keep the venue's sequence
    assert Decimal(rows[0]["open"]) == Decimal(tape[-1]["price"])
    assert Decimal(rows[-1]["close"]) == Decimal(tape[0]["price"])
