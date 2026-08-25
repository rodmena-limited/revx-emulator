"""Golden hashes: the synthetic feed (seed 42) + a fixed order script + 120 clock steps of
500 ms yield a fill sequence whose sha256 is pinned per fill model. Two digests are pinned:
the MODEL hash (the fill model's own output: order, price, quantity, time, reason - guards the
feed and the models) and the ENGINE hash (``fills_hash``: trade ids, fees, maker flags and
settlement order - guards the id scheme and the ledger path). Any change to either flips the
matching pin. Re-pin deliberately (and say so in the changelog) when the engine is meant to
change.

Re-pinned 2026-08-25 after fixing ``Resting.crossed_by`` for resting SELLS (a bid at/over the
ask crosses it; the earlier pins certified three spurious sell fills on the first advance)."""

from __future__ import annotations

from decimal import Decimal

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from revx_emulator.app import create_app
from revx_emulator.config import (
    EmulatorConfig,
    EngineConfig,
    FeedConfig,
    LimitsConfig,
    parse_balances,
)
from tests.conftest import Clock
from tests.unit.helpers import Api, ack_of

STEPS = 120
STEP_MS = 500
# trade_through and queue agree on this tape: the only fill is the -5 bps bid crossed by the
# synthetic walk at +16 s (no print landed AT a resting price, where the two models differ -
# see test_fill_models). The engine digests differ because the active model name is part of
# every settlement line.
GOLDEN: dict[str, str] = {
    "trade_through": "c51da917526d4c96ad1e7be0db649f014054e4d72244d2376300235a8e6aa55b",
    "queue": "c51da917526d4c96ad1e7be0db649f014054e4d72244d2376300235a8e6aa55b",
    "intensity": "6b97962e9b3305f8aa8797a0079088488f78cc0cb0c9c0c96cc9f04afbfadd8e",
}
GOLDEN_ENGINE: dict[str, str] = {
    "trade_through": "e9af9eadbeeef79eb38e26d6c80374faefd1f99e418d52ed649345c796a1dce8",
    "queue": "0991bbaaa77a3e06ec9e7dab8759eacada4002b4370a7eb443358a9b0516aed6",
    "intensity": "78088cafdfc0c90428bfd3d96ee77c03d67bb9c5f8b49fd34f07a2355090fc56",
}


def run(model: str, seed: int, private_key: Ed25519PrivateKey, clock: Clock) -> dict[str, object]:
    clock.now_ms = 1_787_619_200_000
    cfg = EmulatorConfig(
        api_keys={"0123456789abcdef" * 4: private_key.public_key()},
        balances=parse_balances(
            [{"currency": "USD", "available": "100000.00"}, {"currency": "BTC", "available": "1"}]
        ),
        now_ms=clock,
        limits=LimitsConfig(enabled=False),
        feed=FeedConfig(kind="synthetic", seed=seed, step_ms=STEP_MS),
        engine=EngineConfig(fill_model=model, seed=seed),
    )
    with TestClient(create_app(cfg)) as c:
        api = Api(c, private_key, clock)
        book = c.get("/api/2.0/public/order-book/BTC-USD").json()["data"]
        bid, ask = book["bids"][0]["price"], book["asks"][-1]["price"]
        mid = (Decimal(bid) + Decimal(ask)) / 2
        offsets = [("buy", 5), ("buy", 15), ("buy", 40), ("sell", 5), ("sell", 15), ("sell", 40)]
        for i, (side, bps) in enumerate(offsets):
            sign = -1 if side == "buy" else 1
            price = (mid * (1 + Decimal(sign * bps) / 10_000)).quantize(Decimal("0.01"))
            ack = ack_of(api.limit(f"g-{i}", side, format(price, "f"), "0.0002"))
            assert ack["state"] == "new", (side, price, bid, ask)
        for _ in range(STEPS):
            clock.now_ms += STEP_MS
            c.post("/_admin/advance")
        state = c.get("/_admin/state").json()["engine"]
        report = state["fill_models"]["models"][model]
        return {
            "hash": report["hash"],
            "fills": report["fills"],
            "engine_fills": state["fills"],
            "engine_hash": state["fills_hash"],
            "fee": state["balances"],
        }


@pytest.mark.parametrize("model", list(GOLDEN))
def test_golden_hash_is_stable(model: str, private_key: Ed25519PrivateKey, clock: Clock) -> None:
    first = run(model, 42, private_key, clock)
    assert first["fills"], "the hash must cover a non-empty fill sequence (known positive)"
    assert first["engine_fills"] == first["fills"], "the active model's fills reached the ledger"
    assert run(model, 42, private_key, clock) == first, "same replay + seed: same sequence"
    other = run(model, 43, private_key, clock)
    assert other["hash"] != first["hash"] and other["engine_hash"] != first["engine_hash"], (
        "seed matters"
    )
    assert first["hash"] == GOLDEN[model], f"engine changed: {model} now hashes {first['hash']}"
    assert first["engine_hash"] == GOLDEN_ENGINE[model], (
        f"settlement changed: {model} engine digest {first['engine_hash']}"
    )
