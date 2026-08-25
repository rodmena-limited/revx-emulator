"""(c) Intensity: a resting order at distance delta (bps from the mid, on its passive side)
fills as a Poisson event with rate lambda(delta) = A * exp(-k * delta) per second; the draw
uses a seeded RNG consumed in a fixed order, so a seed + the same clock steps reproduce the
same fills. A crossed order (delta <= 0) fills immediately."""

from __future__ import annotations

import math
import random
from collections.abc import Iterable
from decimal import Decimal
from typing import Any

from revx_emulator.feeds.base import Print, Snapshot
from revx_emulator.fills.base import BaseModel, ModelFill, Resting


class IntensityModel(BaseModel):
    name = "intensity"

    def __init__(self, seed: int, a: float = 0.2, k: float = 0.05) -> None:
        super().__init__()
        self.seed, self.a, self.k = seed, a, k
        self._rng = random.Random(seed)
        self.draws = 0

    def reset(self) -> None:
        super().reset()
        self._rng = random.Random(self.seed)
        self.draws = 0

    def on_place(self, resting: Resting, snapshot: Snapshot | None) -> None:
        resting.last_ts = resting.placed_ts
        super().on_place(resting, snapshot)

    def on_prints(self, pair: str, prints: Iterable[Print]) -> list[ModelFill]:
        return []  # the tape drives nothing here; time and distance do

    def rate(self, delta_bps: float) -> float:
        return self.a * math.exp(-self.k * max(delta_bps, 0.0))

    def on_time(self, pair: str, snapshot: Snapshot | None, now_ms: int) -> list[ModelFill]:
        fills: list[ModelFill] = []
        mid = snapshot.mid if snapshot is not None else None
        for r in self._by_pair(pair):
            dt = (now_ms - r.last_ts) / 1000.0
            if dt <= 0 or mid is None or mid <= 0:
                continue
            r.last_ts = now_ms
            signed = (mid - r.price) if r.side == "buy" else (r.price - mid)
            delta_bps = float(signed / mid * Decimal(10_000))
            if delta_bps <= 0:
                fill = self._fill(r, r.leaves, now_ms, "crossed")
            else:
                p_fill = 1.0 - math.exp(-self.rate(delta_bps) * dt)
                self.draws += 1
                if self._rng.random() >= p_fill:
                    continue
                fill = self._fill(r, r.leaves, now_ms, "intensity")
            if fill is not None:
                fills.append(fill)
        return fills

    def describe(self) -> dict[str, Any]:
        base = super().describe()
        base.update({"seed": self.seed, "a": self.a, "k": self.k, "draws": self.draws})
        return base
