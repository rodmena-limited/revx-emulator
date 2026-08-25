"""(a) Trade-through: a resting order fills only when a tape print trades THROUGH its price
(strictly better for the counterparty), for the print's quantity. The most conservative model:
prints AT our price never fill us (someone ahead in the queue took them)."""

from __future__ import annotations

from collections.abc import Iterable

from revx_emulator.feeds.base import Print
from revx_emulator.fills.base import BaseModel, ModelFill


class TradeThroughModel(BaseModel):
    name = "trade_through"

    def on_prints(self, pair: str, prints: Iterable[Print]) -> list[ModelFill]:
        fills: list[ModelFill] = []
        for p in prints:
            remaining = p.quantity
            for r in self._by_pair(pair):
                if remaining <= 0:
                    break
                if r.through(p):
                    fill = self._fill(r, remaining, p.timestamp, "trade_through")
                    if fill is not None:
                        remaining -= fill.quantity
                        fills.append(fill)
        return fills
