"""Feeds: synthetic determinism, replay of jsonl/L2 tapes with timestamps, Redis keys and
streams exactly as the crypto-trader recorder publishes them (fakeredis), manual push."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import fakeredis.aioredis
import pytest
from fastapi.testclient import TestClient

from revx_emulator.app import create_app
from revx_emulator.config import EmulatorConfig, FeedConfig, LimitsConfig
from revx_emulator.feeds.base import Level, Print, Snapshot
from revx_emulator.feeds.l2codec import CodecError, decode_l2_row, from_units, to_units
from revx_emulator.feeds.redis_feed import RedisFeed, book_key, book_stream, trades_key
from revx_emulator.feeds.replay import ReplayFeed, classify
from revx_emulator.feeds.synthetic import SyntheticFeed
from tests.conftest import FROZEN_NOW_MS, Clock

START = {
    "BTC/USD": (Level(Decimal("79628.02"), Decimal("1")), Level(Decimal("79642.55"), Decimal("1")))
}


async def test_synthetic_feed_is_deterministic_and_well_formed() -> None:
    async def run(seed: int) -> list[tuple[str, str, int]]:
        feed = SyntheticFeed(seed, START, step_ms=500)
        await feed.start(FROZEN_NOW_MS)
        out: list[tuple[str, str, int]] = []
        for i in range(1, 41):
            update = await feed.pump(FROZEN_NOW_MS + i * 500)
            snap = update.books["BTC/USD"]
            assert snap.bids[0].price < snap.asks[0].price, "never crossed"
            assert [lv.price for lv in snap.bids] == sorted(
                (lv.price for lv in snap.bids), reverse=True
            )
            assert [lv.price for lv in snap.asks] == sorted(lv.price for lv in snap.asks)
            assert all(lv.quantity % Decimal("0.00000001") == 0 for lv in snap.bids + snap.asks)
            assert all(lv.price % Decimal("0.01") == 0 for lv in snap.bids + snap.asks)
            for p in update.prints["BTC/USD"]:
                out.append((p.id, format(p.price, "f"), p.timestamp))
            out.append((str(snap.best_bid), str(snap.best_ask), snap.timestamp))
        return out

    a, b, c = await run(42), await run(42), await run(43)
    assert a == b and a != c
    ids = [row[0] for row in a if row[0].count("-") == 4]
    assert ids and len(ids) == len(set(ids)), "print ids are unique UUIDs"
    feed = SyntheticFeed(1, START, step_ms=500)
    await feed.start(0)
    assert (await feed.pump(0)).books, "the first pump at start time emits a step"
    assert (await feed.pump(499)).empty, "no step before the next boundary"
    assert len((await feed.pump(1500)).books) == 1 and feed.steps == 4
    assert feed.describe()["steps"] == 4


def test_l2_codec_round_trips_and_refuses_off_step_values() -> None:
    step = Decimal("0.01")
    assert to_units(Decimal("79628.02"), step) == 7962802
    assert from_units(7962802, step) == Decimal("79628.02")
    assert str(from_units(7962802, step)) == "79628.02"
    with pytest.raises(CodecError):
        to_units(Decimal("79628.025"), step)
    row = {"px_step": "0.01", "qty_step": "0.00000001", "symbol": "BTC-USD", "recv_ts": 5}
    row.update({"bid_px_1": 7962802, "bid_qty_1": 100, "bid_cnt_1": 1})
    row.update({"bid_px_2": 7962602, "bid_qty_2": 200, "bid_cnt_2": 2})
    row.update({"ask_px_1": 7964255, "ask_qty_1": 300, "ask_cnt_1": 1})
    bids, asks = decode_l2_row(row)
    assert bids == (
        Level(Decimal("79628.02"), Decimal("0.00000100"), 1),
        Level(Decimal("79626.02"), Decimal("0.00000200"), 2),
    )
    assert asks == (Level(Decimal("79642.55"), Decimal("0.00000300"), 1),)
    ts, pair, snap = classify(row)
    assert ts == 5 and pair == "BTC/USD" and isinstance(snap, Snapshot)
    with pytest.raises(CodecError):
        classify({"symbol": "BTC-USD", "px_step": "0.01"})  # not a book, not a trade


def _write_tape(root: Path) -> None:
    l2 = {"symbol": "BTC-USD", "recv_ts": 1_000, "px_step": "0.01", "qty_step": "0.00000001",
          "bid_px_1": 10000, "bid_qty_1": 100000000, "bid_cnt_1": 1,
          "ask_px_1": 10100, "ask_qty_1": 100000000, "ask_cnt_1": 1}  # fmt: skip
    payload = {"symbol": "BTC-USD", "recv_ts": 3_000, "bids": [["99.00", "2", 1]],
               "asks": [["100.00", "1", 1]], "metadata_region": "UK"}  # fmt: skip
    trades = [
        {"symbol": "BTC-USD", "id": "t-1", "price": "100.50", "quantity": "0.1", "side": "buy",
         "ts": 2_000},
        {"symbol": "BTC-USD", "id": "t-2", "price": "99.50", "quantity": "0.2", "side": "sell",
         "ts": 4_000},
    ]  # fmt: skip
    (root / "revx_l2_25").mkdir()
    (root / "revx_l2_25" / "a.jsonl").write_text(json.dumps(payload) + "\n" + json.dumps(l2) + "\n")
    (root / "trades.jsonl").write_text("\n".join(json.dumps(t) for t in trades) + "\nnot json\n")


async def test_replay_feed_follows_the_tape_clock(tmp_path: Path) -> None:
    _write_tape(tmp_path)
    feed = ReplayFeed(tmp_path, speed=2.0)
    assert [r[0] for r in feed.rows] == [1_000, 2_000, 3_000, 4_000] and feed.notes
    await feed.start(500_000)
    first = await feed.pump(500_000)
    assert first.books["BTC/USD"].best_bid == Decimal("100.00") and not first.prints
    assert (await feed.pump(500_400)).empty, "400 ms * speed 2 = 800 ms of tape: nothing yet"
    second = await feed.pump(500_500)  # tape 2_000
    assert [p.id for p in second.prints["BTC/USD"]] == ["t-1"] and not second.books
    third = await feed.pump(501_500)  # tape 4_000: the book at 3_000 and the print at 4_000
    assert third.books["BTC/USD"].region == "UK" and third.books["BTC/USD"].best_bid == Decimal(
        "99.00"
    )
    assert [p.id for p in third.prints["BTC/USD"]] == ["t-2"]
    assert feed.exhausted and feed.describe()["position"] == 4
    with pytest.raises(FileNotFoundError):
        ReplayFeed(tmp_path / "missing")


def test_replay_feed_drives_the_emulator(tmp_path: Path, clock: Clock) -> None:
    _write_tape(tmp_path)
    cfg = EmulatorConfig(
        now_ms=clock,
        limits=LimitsConfig(enabled=False),
        feed=FeedConfig(kind="replay", replay_dir=tmp_path),
    )
    with TestClient(create_app(cfg)) as c:
        book = c.get("/api/2.0/public/order-book/BTC-USD").json()["data"]
        assert book["bids"][0]["price"] == "100.00", "the first tape book replaced the fixture"
        clock.now_ms += 3_000
        c.post("/_admin/advance")
        book = c.get("/api/2.0/public/order-book/BTC-USD", params={"region": "UK"}).json()["data"]
        assert book["bids"][0]["price"] == "99.00"
        eea = c.get("/api/2.0/public/order-book/BTC-USD", params={"region": "EEA"}).json()["data"]
        assert eea["bids"][0]["price"] == "99.00", (
            "EEA has no tagged feed of its own: it mirrors the UK row instead of staying stale"
        )
        summary = c.get("/_admin/state").json()["market"]["symbols"]["BTC/USD"]
        assert summary["fed_regions"] == ["UK"] and summary["account"]["best_bid"] == "99.00"
        eea_book = {"symbol": "BTC-USD", "region": "EEA", "bids": [["98.00", "1"]]}
        eea_book["asks"] = [["101.00", "1"]]
        push = c.post("/_admin/feed", json=eea_book)
        assert push.status_code == 200
        eea = c.get("/api/2.0/public/order-book/BTC-USD", params={"region": "EEA"}).json()["data"]
        uk = c.get("/api/2.0/public/order-book/BTC-USD", params={"region": "UK"}).json()["data"]
        assert eea["bids"][0]["price"] == "98.00" and uk["bids"][0]["price"] == "99.00", (
            "once EEA has its own tagged update the regions diverge and UK is left alone"
        )
        summary = c.get("/_admin/state").json()["market"]["symbols"]["BTC/USD"]
        assert summary["fed_regions"] == ["EEA", "UK"]
        expected = {"region": "UK", "best_bid": "99.00", "best_ask": "100.00", "timestamp": 3_000}
        assert summary["account"] == expected, "the account (UK) ladder did not move"
        tape = c.get("/api/1.0/public/trades/all", params={"symbol": "BTC-USD", "limit": 2}).json()
        assert [t["id"] for t in tape["data"]] == ["t-2", "t-1"]
        state = c.get("/_admin/state").json()
        assert state["engine"]["feed"]["kind"] == "replay" and state["engine"]["feed"]["exhausted"]
        assert state["config"]["feed"]["replay_dir"] == str(tmp_path)


def _book_payload(seq: int, run_id: str, bid: str, ask: str, ts: int) -> str:
    return json.dumps(
        {
            "symbol": "BTC-USD",
            "bids": [[bid, "0.5", 1], [str(Decimal(bid) - 1), "1", 2]],
            "asks": [[ask, "0.7", 1]],
            "best_bid": bid,
            "best_ask": ask,
            "recv_ts": ts,
            "run_id": run_id,
            "seq": seq,
            "origin": "auth@127.0.0.1:8305",
        }
    )


async def test_redis_feed_reads_the_recorder_keys_and_streams() -> None:
    r = fakeredis.aioredis.FakeRedis()
    feed = RedisFeed("redis://unused", ("BTC-USD",), client=r)
    assert (await feed.pump(1)).empty and feed.errors == 0, "dead recorder: no keys, no data"
    await r.set("ct:md:origin", "auth@127.0.0.1:8305")
    await r.set("ct:hb:recorder", "123")
    await r.set(book_key("BTC-USD"), _book_payload(1, "run-a", "100.00", "101.00", 10), ex=3)
    await r.xadd(book_stream("BTC-USD"), {"j": _book_payload(1, "run-a", "100.00", "101.00", 10)})
    await r.set(
        trades_key("BTC-USD"),
        json.dumps([
            {"id": "t-2", "price": "100.5", "quantity": "0.1", "side": "buy", "ts": 9},
            {"id": "t-1", "price": "100.4", "quantity": "0.2", "side": "sell", "ts": 8},
        ]),
    )  # fmt: skip
    update = await feed.pump(2)
    assert update.books["BTC/USD"].best_bid == Decimal("100.00")
    assert update.books["BTC/USD"].bids[1] == Level(Decimal("99.00"), Decimal("1"), 2)
    assert [p.id for p in update.prints["BTC/USD"]] == ["t-1", "t-2"], "oldest first"
    assert feed.origin == "auth@127.0.0.1:8305" and feed.heartbeat_ms == 123
    assert (await feed.pump(3)).empty, "same seq, same prints: nothing new"
    # new stream entries of the live run are applied; another run's entries are ignored
    await r.xadd(book_stream("BTC-USD"), {"j": _book_payload(2, "run-a", "100.10", "101.00", 11)})
    await r.xadd(book_stream("BTC-USD"), {"j": _book_payload(99, "run-b", "50.00", "51.00", 12)})
    await r.xadd(book_stream("BTC-USD"), {"j": _book_payload(3, "run-a", "100.20", "101.00", 13)})
    update = await feed.pump(4)
    assert update.books["BTC/USD"].best_bid == Decimal("100.20") and feed.books_applied == 3
    # last-value key alone (stream silent) still moves the book when its seq advances
    await r.set(book_key("BTC-USD"), _book_payload(4, "run-a", "100.30", "101.00", 14), ex=3)
    assert (await feed.pump(5)).books["BTC/USD"].best_bid == Decimal("100.30")
    # a new trades key with one fresh print yields exactly that print
    await r.set(
        trades_key("BTC-USD"),
        json.dumps([{"id": "t-3", "price": "100.6", "quantity": "0.3", "side": "buy", "ts": 15},
                    {"id": "t-2", "price": "100.5", "quantity": "0.1", "side": "buy", "ts": 9}]),
    )  # fmt: skip
    assert [p.id for p in (await feed.pump(6)).prints["BTC/USD"]] == ["t-3"]
    await r.set(book_key("BTC-USD"), "{not json", ex=3)
    assert (await feed.pump(7)).empty and feed.errors == 1 and feed.last_error
    assert feed.describe()["run_ids"] == {"BTC-USD": "run-a"}
    await feed.close()


async def test_redis_feed_follows_a_recorder_restart() -> None:
    """A new run_id restarts seq at 1: nothing of the new run may be skipped or dropped
    because the old run's seq high-water mark is still around."""
    r = fakeredis.aioredis.FakeRedis()
    feed = RedisFeed("redis://unused", ("BTC-USD",), client=r)
    await r.set(book_key("BTC-USD"), _book_payload(500, "run-a", "100.00", "101.00", 10))
    await r.xadd(book_stream("BTC-USD"), {"j": _book_payload(500, "run-a", "100.00", "101.00", 10)})
    assert (await feed.pump(1)).books["BTC/USD"].best_bid == Decimal("100.00")
    assert feed.describe()["run_ids"] == {"BTC-USD": "run-a"}
    # restart: run-b, seq 1 on the last-value key and the stream
    await r.set(book_key("BTC-USD"), _book_payload(1, "run-b", "200.00", "201.00", 20))
    await r.xadd(book_stream("BTC-USD"), {"j": _book_payload(1, "run-b", "200.00", "201.00", 20)})
    assert (await feed.pump(2)).books["BTC/USD"].best_bid == Decimal("200.00")
    assert feed.describe()["run_ids"] == {"BTC-USD": "run-b"}
    applied_before = feed.books_applied
    for seq, bid in ((2, "200.10"), (3, "200.20")):
        await r.xadd(
            book_stream("BTC-USD"), {"j": _book_payload(seq, "run-b", bid, "201.00", 20 + seq)}
        )
    await r.set(book_key("BTC-USD"), _book_payload(3, "run-b", "200.20", "201.00", 23))
    update = await feed.pump(3)
    assert update.books["BTC/USD"].best_bid == Decimal("200.20")
    assert feed.books_applied == applied_before + 2, "seq 2 AND 3 came through the stream path"
    # the seq that equals the OLD run's high-water mark must not be dropped
    await r.xadd(book_stream("BTC-USD"), {"j": _book_payload(500, "run-b", "250.00", "251.00", 30)})
    await r.set(book_key("BTC-USD"), _book_payload(500, "run-b", "250.00", "251.00", 30))
    assert (await feed.pump(4)).books["BTC/USD"].best_bid == Decimal("250.00")
    assert (await feed.pump(5)).empty, "nothing new: no re-application"
    # a third run whose FIRST seq equals the previous run's last seq (500) must still apply
    await r.set(book_key("BTC-USD"), _book_payload(500, "run-c", "300.00", "301.00", 40))
    assert (await feed.pump(6)).books["BTC/USD"].best_bid == Decimal("300.00"), (
        "same seq number, new run: the high-water mark was reset on the run change"
    )
    assert feed.describe()["run_ids"] == {"BTC-USD": "run-c"}
    await feed.close()


async def test_redis_feed_inside_the_app(clock: Clock) -> None:
    r = fakeredis.aioredis.FakeRedis()
    await r.set(book_key("ETH-USD"), json.dumps({"symbol": "ETH-USD", "bids": [["2000.00", "1", 1]],
        "asks": [["2001.00", "1", 1]], "recv_ts": 1, "run_id": "x", "seq": 1}))  # fmt: skip
    feed = RedisFeed("redis://unused", ("ETH-USD",), client=r)
    cfg = EmulatorConfig(
        now_ms=clock, limits=LimitsConfig(enabled=False), feed=FeedConfig(kind="redis")
    )
    with TestClient(create_app(cfg, feed=feed)) as c:
        book = c.get("/api/2.0/public/order-book/ETH-USD").json()["data"]
        assert book["bids"][0]["price"] == "2000.00" and book["asks"][-1]["price"] == "2001.00"
        state = c.get("/_admin/state").json()
        assert state["engine"]["feed"]["kind"] == "redis"
        assert state["config"]["feed"]["redis_url"] == "redis://127.0.0.1:6379/2"


def test_manual_push_validates_and_applies(client: TestClient) -> None:
    assert client.post("/_admin/feed", json={"symbol": "ETH-BTC"}).status_code == 400
    assert client.post("/_admin/feed", json={"symbol": "BTC-USD", "bids": "x"}).status_code == 400
    resp = client.post(
        "/_admin/feed",
        json={
            "symbol": "BTC-USD",
            "bids": [["1.00", "1"], ["2.00", "1"]],
            "asks": [{"price": "3.00", "quantity": "1", "count": 4}],
        },
    )
    assert resp.status_code == 200 and resp.json()["books"] == 1
    book = client.get("/api/2.0/public/order-book/BTC-USD").json()["data"]
    assert [b["price"] for b in book["bids"]] == ["2.00", "1.00"] and book["asks"][0]["count"] == 4
    assert Print("a", Decimal(1), Decimal(1), 1, "buy").side == "buy"


def test_feed_config_validation() -> None:
    with pytest.raises(ValueError, match="replay_dir"):
        FeedConfig(kind="replay")
    with pytest.raises(ValueError, match="feed kind"):
        FeedConfig(kind="venue")
    assert FeedConfig(redis_url="redis://:secret@host:6379/2").to_wire()["redis_url"] == (
        "redis://***@host:6379/2"
    )
