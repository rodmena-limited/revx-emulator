"""Run the three models side by side; one is ACTIVE (its fills hit the ledger), the others
shadow the same feed and are reported next to it in ``/_admin/state``.

Golden hash: sha256 over ``seq|order_id|price|quantity|ts|reason`` lines of a model's fill
sequence - the MODEL's output only (trade ids, fees and settlement are digested separately by
``MatchingEngine.state()["fills_hash"]``). Same feed + seed + request script -> same hash.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable
from decimal import Decimal
from typing import Any

from revx_emulator.feeds.base import Print, Snapshot
from revx_emulator.fills.base import FillModel, ModelFill, Resting
from revx_emulator.fills.intensity import IntensityModel
from revx_emulator.fills.predatory import PredatoryModel
from revx_emulator.fills.queue import QueueModel
from revx_emulator.fills.trade_through import TradeThroughModel

MODEL_ORDER = ("trade_through", "queue", "intensity", "predatory")


def fill_line(seq: int, f: ModelFill) -> str:
    return "|".join(
        [
            str(seq),
            f.order_id,
            format(f.price, "f"),
            format(f.quantity, "f"),
            str(f.ts),
            f.reason,
        ]
    )


class FillRunner:
    def __init__(
        self,
        active: str,
        *,
        seed: int = 0,
        intensity_a: float = 0.2,
        intensity_k: float = 0.05,
        on_fill: Callable[[str], None] | None = None,
    ) -> None:
        if active not in MODEL_ORDER:
            raise ValueError(f"unknown fill model {active!r}")
        self.active = active
        self.models: dict[str, FillModel] = {
            "trade_through": TradeThroughModel(),
            "queue": QueueModel(),
            "intensity": IntensityModel(seed, intensity_a, intensity_k),
            "predatory": PredatoryModel(),
        }
        self._on_fill = on_fill
        self.reset()

    def reset(self) -> None:
        self.fills: dict[str, list[ModelFill]] = {name: [] for name in MODEL_ORDER}
        self._hashes: dict[str, hashlib._Hash] = {n: hashlib.sha256() for n in MODEL_ORDER}
        self.filled_qty: dict[str, Decimal] = dict.fromkeys(MODEL_ORDER, Decimal(0))
        for model in self.models.values():
            reset = getattr(model, "reset", None)
            if callable(reset):
                reset()

    def _record(self, name: str, fills: list[ModelFill]) -> None:
        for f in fills:
            self.fills[name].append(f)
            self.filled_qty[name] += f.quantity
            self._hashes[name].update((fill_line(len(self.fills[name]), f) + "\n").encode())
            if self._on_fill is not None:
                self._on_fill(name)

    def _dispatch(self, call: Callable[[FillModel], list[ModelFill]]) -> list[ModelFill]:
        active: list[ModelFill] = []
        for name in MODEL_ORDER:
            fills = call(self.models[name])
            self._record(name, fills)
            if name == self.active:
                active = fills
        return active

    # -- events -------------------------------------------------------------------------
    def on_place(self, resting: Resting, snapshot: Snapshot | None) -> None:
        for name in MODEL_ORDER:
            copy = Resting(
                resting.order_id,
                resting.pair,
                resting.side,
                resting.price,
                resting.leaves,
                resting.placed_ts,
            )
            self.models[name].on_place(copy, snapshot)

    def on_cancel(self, order_id: str) -> None:
        for model in self.models.values():
            model.on_cancel(order_id)

    def on_book(self, pair: str, snapshot: Snapshot, now_ms: int) -> list[ModelFill]:
        return self._dispatch(lambda m: m.on_book(pair, snapshot, now_ms))

    def on_prints(self, pair: str, prints: Iterable[Print]) -> list[ModelFill]:
        batch = list(prints)
        return self._dispatch(lambda m: m.on_prints(pair, batch))

    def on_time(self, pair: str, snapshot: Snapshot | None, now_ms: int) -> list[ModelFill]:
        return self._dispatch(lambda m: m.on_time(pair, snapshot, now_ms))

    # -- reporting ----------------------------------------------------------------------
    def digest(self, name: str | None = None) -> str:
        return self._hashes[name or self.active].hexdigest()

    def state(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "models": {
                name: {
                    "active": name == self.active,
                    "fills": len(self.fills[name]),
                    "filled_quantity": format(self.filled_qty[name], "f"),
                    "hash": self.digest(name),
                    **self.models[name].describe(),
                }
                for name in MODEL_ORDER
            },
        }
