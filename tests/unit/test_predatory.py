"""The predatory model: every fill is immediately followed by an adverse move - and
NOTHING else fills. Built for crypto-trader's adversarial survival harness (#126 B3)."""

from __future__ import annotations

from decimal import Decimal

from revx_emulator.fills.predatory import PredatoryModel
from revx_emulator.fills.runner import FillRunner
from tests.unit.test_fill_models import PAIR, book, print_at, resting

D = Decimal


def test_a_bid_fills_only_on_a_down_move_and_a_sell_only_on_an_up_move() -> None:
    model = PredatoryModel(move_bps=1.0)
    model.on_place(resting("b1", "buy", "100"), book("100", "100.02"))
    model.on_place(resting("s1", "sell", "100.02"), book("100", "100.02"))
    assert model.on_book(PAIR, book("100", "100.02"), 1000) == [], "first sight: no reference"
    down = model.on_book(PAIR, book("99.5", "99.52"), 2000)
    assert [(f.order_id, f.reason) for f in down] == [("b1", "predatory")], (
        "the market fell: the BID bought the top; the ask is untouched"
    )
    up = model.on_book(PAIR, book("100.5", "100.52"), 3000)
    assert [f.order_id for f in up] == ["s1"], "the market rose: the ASK sold the bottom"


def test_benign_wobble_and_prints_fill_nothing() -> None:
    """Both directions of toxicity: a sub-threshold move is not adverse enough to predate,
    and a print through our price - the neutral models' bread - feeds nobody here."""
    model = PredatoryModel(move_bps=5.0)
    model.on_place(resting("b1", "buy", "100"), book("100", "100.02"))
    model.on_book(PAIR, book("100", "100.02"), 1000)
    assert model.on_book(PAIR, book("99.999", "100.019"), 2000) == [], "0.1 bps: noise"
    assert model.on_prints(PAIR, [print_at("99", "5")]) == [], "prints never fill here"
    assert "b1" in model.resting


def test_the_runner_carries_predatory_beside_the_neutral_three() -> None:
    runner = FillRunner("predatory", seed=7)
    runner.on_place(resting("b1", "buy", "100"), book("100", "100.02"))
    runner.on_book(PAIR, book("100", "100.02"), 1000)
    active = runner.on_book(PAIR, book("99", "99.02"), 2000)
    assert [f.reason for f in active] == ["predatory"], "the ACTIVE model's fills surface"
    state = runner.state()
    assert state["active"] == "predatory" and "predatory" in state["models"]
    assert state["models"]["queue"]["active"] is False, "the neutral three still shadow"
