"""Deterministic synthetic market: a seeded random walk of the mid, a 25-level book around
it and a Poisson-ish tape, one step per ``step_ms`` of EMULATOR time.

Determinism contract: the same seed and the same sequence of ``pump(now_ms)`` calls yield the
same books, prints and print ids (ids are drawn from the seeded RNG, not ``uuid4``). This is
what the golden-hash test relies on, so the RNG is consumed in a fixed order per step.
"""

from __future__ import annotations

import random
import uuid
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from revx_emulator.feeds.base import FeedUpdate, Level, Print, Snapshot

QUOTE_STEP = Decimal("0.01")
BASE_STEP = Decimal("0.00000001")
LEVELS = 25


def _q(value: Decimal, step: Decimal) -> Decimal:
    return value.quantize(step, rounding=ROUND_HALF_UP)


class SyntheticFeed:
    name = "synthetic"

    def __init__(
        self,
        seed: int,
        start: dict[str, tuple[Level, Level]],
        *,
        step_ms: int = 500,
        vol_bps: float = 0.5,
        print_rate: float = 0.7,
        through_prob: float = 0.15,
    ) -> None:
        """``start``: pair -> (best bid, best ask) used as the first mid and spread."""
        if not start:
            raise ValueError("synthetic feed needs at least one pair")
        self.seed = seed
        self.step_ms = step_ms
        self.vol_bps = vol_bps
        self.print_rate = print_rate
        self.through_prob = through_prob
        self._rng = random.Random(seed)
        self._mid: dict[str, Decimal] = {}
        self._spread: dict[str, Decimal] = {}
        for pair, (bid, ask) in sorted(start.items()):
            self._mid[pair] = (bid.price + ask.price) / 2
            self._spread[pair] = max(ask.price - bid.price, QUOTE_STEP * 2)
        self._next_step_ms: int | None = None
        self.steps = 0
        self.prints_emitted = 0

    async def start(self, now_ms: int) -> None:
        self._next_step_ms = now_ms

    async def close(self) -> None:
        return None

    def describe(self) -> dict[str, Any]:
        return {
            "kind": self.name,
            "seed": self.seed,
            "step_ms": self.step_ms,
            "steps": self.steps,
            "prints": self.prints_emitted,
            "mids": {pair: format(_q(mid, QUOTE_STEP), "f") for pair, mid in self._mid.items()},
        }

    async def pump(self, now_ms: int) -> FeedUpdate:
        update = FeedUpdate()
        if self._next_step_ms is None:
            self._next_step_ms = now_ms
        while self._next_step_ms <= now_ms:
            ts = self._next_step_ms
            for pair in sorted(self._mid):
                snapshot, prints = self._step(pair, ts)
                update.books[pair] = snapshot
                update.prints.setdefault(pair, []).extend(prints)
            self._next_step_ms += self.step_ms
            self.steps += 1
        return update

    def _step(self, pair: str, ts: int) -> tuple[Snapshot, list[Print]]:
        rng = self._rng
        mid = self._mid[pair]
        mid = mid * (1 + Decimal(repr(rng.gauss(0.0, self.vol_bps))) / 10_000)
        mid = max(mid, QUOTE_STEP * 100)
        self._mid[pair] = mid
        half = self._spread[pair] / 2
        bid0 = _q(mid - half, QUOTE_STEP)
        ask0 = max(_q(mid + half, QUOTE_STEP), bid0 + QUOTE_STEP)
        bids: list[Level] = []
        asks: list[Level] = []
        for i in range(LEVELS):
            gap = QUOTE_STEP * (1 + rng.randint(0, 40)) * i
            bids.append(Level(bid0 - gap, self._qty(rng), rng.randint(1, 3)))
            asks.append(Level(ask0 + gap, self._qty(rng), rng.randint(1, 3)))
        bids = _dedupe(bids, reverse=True)
        asks = _dedupe(asks, reverse=False)
        prints: list[Print] = []
        n = 0
        while rng.random() < self.print_rate and n < 4:
            n += 1
            seller = rng.random() < 0.5
            depth = 0
            if rng.random() < self.through_prob:
                depth = rng.randint(1, 3)
            level = (bids if seller else asks)[min(depth, LEVELS - 1)]
            qty = min(level.quantity, self._qty(rng))
            prints.append(
                Print(
                    id=str(uuid.UUID(int=rng.getrandbits(128), version=4)),
                    price=level.price,
                    quantity=qty,
                    timestamp=ts,
                    side="sell" if seller else "buy",
                )
            )
        self.prints_emitted += len(prints)
        return Snapshot(pair, tuple(bids), tuple(asks), ts), prints

    @staticmethod
    def _qty(rng: random.Random) -> Decimal:
        return max(_q(Decimal(repr(rng.lognormvariate(-4.0, 1.0))), BASE_STEP), BASE_STEP)


def _dedupe(levels: list[Level], *, reverse: bool) -> list[Level]:
    seen: dict[Decimal, Level] = {}
    for lv in levels:
        if lv.price not in seen:
            seen[lv.price] = lv
    return sorted(seen.values(), key=lambda lv: lv.price, reverse=reverse)
