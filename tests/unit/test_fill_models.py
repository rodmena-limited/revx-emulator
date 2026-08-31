"""The three fill models on hand-built books and prints; the runner keeps them side by side."""

from __future__ import annotations

from decimal import Decimal

import pytest

from revx_emulator.feeds.base import Level, Print, Snapshot
from revx_emulator.fills.base import Resting
from revx_emulator.fills.intensity import IntensityModel
from revx_emulator.fills.queue import QueueModel
from revx_emulator.fills.runner import FillRunner
from revx_emulator.fills.trade_through import TradeThroughModel

D = Decimal
PAIR = "BTC/USD"


def book(bid: str, ask: str, *, bid_qty: str = "1", ask_qty: str = "1", ts: int = 1000) -> Snapshot:
    return Snapshot(
        PAIR,
        (Level(D(bid), D(bid_qty)), Level(D(bid) - 1, D("5"))),
        (Level(D(ask), D(ask_qty)), Level(D(ask) + 1, D("5"))),
        ts,
    )


def resting(oid: str, side: str, price: str, qty: str = "0.5", ts: int = 1000) -> Resting:
    return Resting(oid, PAIR, side, D(price), D(qty), ts)


def print_at(price: str, qty: str, ts: int = 2000, side: str = "sell") -> Print:
    return Print(f"p-{price}-{qty}-{ts}", D(price), D(qty), ts, side)


def test_trade_through_needs_a_print_strictly_through() -> None:
    model = TradeThroughModel()
    model.on_place(resting("b1", "buy", "100"), book("101", "102"))
    assert model.on_prints(PAIR, [print_at("100", "1")]) == [], "AT our price: not ours"
    assert model.on_prints(PAIR, [print_at("100.5", "1")]) == [], "above: not through a bid"
    fills = model.on_prints(PAIR, [print_at("99.99", "0.2")])
    assert [(f.quantity, f.reason) for f in fills] == [(D("0.2"), "trade_through")]
    assert fills[0].price == D("100"), "we fill at OUR price (maker)"
    fills = model.on_prints(PAIR, [print_at("99", "5")])
    assert fills[0].quantity == D("0.3") and "b1" not in model.resting, "capped at leaves"


def test_trade_through_distributes_one_print_best_price_first() -> None:
    model = TradeThroughModel()
    model.on_place(resting("low", "buy", "99"), None)
    model.on_place(resting("high", "buy", "100"), None)
    fills = model.on_prints(PAIR, [print_at("98", "0.7")])
    assert [(f.order_id, f.quantity) for f in fills] == [("high", D("0.5")), ("low", D("0.2"))]
    sells = TradeThroughModel()
    sells.on_place(resting("s1", "sell", "110"), None)
    assert sells.on_prints(PAIR, [print_at("110", "1", side="buy")]) == []
    assert sells.on_prints(PAIR, [print_at("110.01", "1", side="buy")])[0].quantity == D("0.5")


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_crossing_book_fills_every_model(side: str) -> None:
    """A resting bid is crossed when the best ASK is at/under it; a resting ask when the best
    BID is at/over it. Both directions for each model: a normal book leaves the order alone,
    a crossing book fills it once."""
    price = "100" if side == "buy" else "110"
    normal = [book("99", "101"), book("99", "100.5")] if side == "buy" else [
        book("100", "101"), book("109.99", "110.5")
    ]  # fmt: skip
    crossing = book("98", "100") if side == "buy" else book("110", "111")
    for model in (TradeThroughModel(), QueueModel(), IntensityModel(1)):
        model.on_place(resting("o1", side, price), normal[0])
        for snap in normal:
            assert model.on_book(PAIR, snap, 3000) == [], f"{model.name}: not crossed"
        fills = model.on_book(PAIR, crossing, 3000)
        assert [(f.order_id, f.quantity, f.reason) for f in fills] == [("o1", D("0.5"), "crossed")]
        assert model.on_book(PAIR, crossing, 3001) == [], "nothing left"
    through = book("111", "112")
    for model in (TradeThroughModel(), QueueModel(), IntensityModel(1)):
        model.on_place(resting("o2", side, price), normal[0])
        touched = crossing if side == "buy" else through
        assert [f.reason for f in model.on_book(PAIR, touched, 3000)] == ["crossed"]


def test_queue_position_consumes_at_price_prints_first() -> None:
    model = QueueModel()
    model.on_place(resting("b1", "buy", "100"), book("100", "101", bid_qty="2"))
    r = model.resting["b1"]
    assert r.queue_ahead == D("2") and r.displayed == D("2")
    assert model.on_prints(PAIR, [print_at("100", "1.5")]) == [], "1.5 of the 2 ahead traded"
    assert r.queue_ahead == D("0.5")
    fills = model.on_prints(PAIR, [print_at("100", "0.8")])
    assert [(f.quantity, f.reason) for f in fills] == [(D("0.3"), "at_price")]
    assert r.queue_ahead == 0 and r.leaves == D("0.2")
    fills = model.on_prints(PAIR, [print_at("100", "5")])
    assert fills[0].quantity == D("0.2") and "b1" not in model.resting


def test_queue_shrinks_proportionally_on_cancels_and_through_prints_skip_it() -> None:
    model = QueueModel()
    model.on_place(resting("b1", "buy", "100"), book("100", "101", bid_qty="4"))
    r = model.resting["b1"]
    assert model.on_book(PAIR, book("100", "101", bid_qty="2"), 3000) == []
    assert r.queue_ahead == D("2"), "half the displayed size left: half the queue ahead"
    model.on_book(PAIR, book("100", "101", bid_qty="3"), 3001)
    assert r.queue_ahead == D("2"), "growth behind us does not move us back"
    fills = model.on_prints(PAIR, [print_at("99.5", "0.1")])
    assert fills[0].reason == "trade_through" and r.leaves == D("0.4")
    assert r.queue_ahead == D("2"), "a through print does not touch the at-price queue"
    empty = QueueModel()
    empty.on_place(resting("b2", "buy", "100"), book("99", "101"))
    assert empty.resting["b2"].queue_ahead == 0, "nobody displayed at our level: we are first"
    assert empty.on_prints(PAIR, [print_at("100", "0.1")])[0].reason == "at_price"


def test_intensity_is_seeded_and_distance_sensitive() -> None:
    def run(seed: int, price: str) -> list[int]:
        model = IntensityModel(seed, a=0.5, k=0.05)
        model.on_place(resting("b1", "buy", price, ts=0), book("100", "101", ts=0))
        stamps = []
        for t in range(1_000, 120_000, 1_000):
            for f in model.on_time(PAIR, book("100", "101", ts=t), t):
                stamps.append(f.ts)
        return stamps

    assert run(1, "100.4") == run(1, "100.4"), "same seed, same clock steps: same fills"
    assert run(1, "100.4") != run(2, "100.4"), "the seed matters (negative control)"
    assert run(1, "100.4") and run(1, "100.4")[0] > 0, "10 bps away: fills within 2 minutes"
    assert run(1, "99") == [], "149 bps away: lambda ~ 3e-4/s, nothing in 2 minutes"
    model = IntensityModel(0)
    assert model.rate(0.0) == model.a and model.rate(20.0) < model.rate(10.0) < model.a
    crossed = IntensityModel(0)
    crossed.on_place(resting("b1", "buy", "100.5", ts=0), None)
    fills = crossed.on_time(PAIR, book("100", "101", ts=10), 10)
    assert fills and fills[0].reason == "crossed"
    assert crossed.on_prints(PAIR, [print_at("90", "9")]) == [], "the tape drives nothing here"


def test_runner_reports_models_side_by_side_and_hashes_the_active_sequence() -> None:
    runner = FillRunner("queue", seed=3)
    runner.on_place(resting("b1", "buy", "100"), book("100", "101", bid_qty="2"))
    active = runner.on_prints(PAIR, [print_at("100", "0.5")])
    assert active == [], "queue model: 2 ahead of us"
    state = runner.state()
    assert state["active"] == "queue" and list(state["models"]) == [
        "trade_through",
        "queue",
        "intensity",
        "predatory",
    ]
    assert all(m["fills"] == 0 for m in state["models"].values())
    active = runner.on_prints(PAIR, [print_at("99", "0.1")])
    assert len(active) == 1 and active[0].reason == "trade_through"
    state = runner.state()
    assert state["models"]["queue"]["fills"] == state["models"]["trade_through"]["fills"] == 1
    assert state["models"]["intensity"]["fills"] == 0
    empty = FillRunner("queue", seed=3).digest("queue")
    assert runner.digest("queue") != empty and runner.digest("intensity") == empty
    twin = FillRunner("trade_through", seed=3)
    twin.on_place(resting("b1", "buy", "100"), book("100", "101", bid_qty="2"))
    twin.on_prints(PAIR, [print_at("100", "0.5")])
    twin_active = twin.on_prints(PAIR, [print_at("99", "0.1")])
    assert twin_active == active, "same events: the same fill whichever model is active"
    assert twin.digest("queue") == runner.digest("queue")
    runner.on_cancel("b1")
    assert all(m["resting"] == 0 for m in runner.state()["models"].values())
