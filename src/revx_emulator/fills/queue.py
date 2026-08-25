"""(b) Queue + prints: queue position = quantity displayed at our level when we joined it.
Prints AT our price consume the queue ahead first, the remainder fills us; prints THROUGH
our price fill us outright (price priority). When the displayed quantity at our level shrinks
between two books without prints explaining it (cancels ahead of us), the queue ahead shrinks
proportionally - the share of the cancels is assumed uniform along the queue."""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal

from revx_emulator.feeds.base import Print, Snapshot
from revx_emulator.fills.base import BaseModel, ModelFill, Resting


class QueueModel(BaseModel):
    name = "queue"

    def on_place(self, resting: Resting, snapshot: Snapshot | None) -> None:
        displayed = snapshot.displayed(resting.side, resting.price) if snapshot else Decimal(0)
        resting.queue_ahead = displayed
        resting.displayed = displayed
        super().on_place(resting, snapshot)

    def on_book(self, pair: str, snapshot: Snapshot, now_ms: int) -> list[ModelFill]:
        for r in self._by_pair(pair):
            shown = snapshot.displayed(r.side, r.price)
            if shown < r.displayed and r.displayed > 0:
                r.queue_ahead = r.queue_ahead * shown / r.displayed
            r.displayed = shown
        return super().on_book(pair, snapshot, now_ms)

    def on_prints(self, pair: str, prints: Iterable[Print]) -> list[ModelFill]:
        fills: list[ModelFill] = []
        for p in prints:
            remaining = p.quantity
            for r in self._by_pair(pair):
                if remaining <= 0:
                    break
                if r.through(p):
                    fill = self._fill(r, remaining, p.timestamp, "trade_through")
                elif r.at_price(p):
                    ahead = min(r.queue_ahead, remaining)
                    r.queue_ahead -= ahead
                    r.displayed = max(r.displayed - ahead, Decimal(0))
                    remaining -= ahead
                    fill = self._fill(r, remaining, p.timestamp, "at_price")
                else:
                    continue
                if fill is not None:
                    remaining -= fill.quantity
                    fills.append(fill)
        return fills

    def describe(self) -> dict[str, object]:
        base = super().describe()
        base["queue_ahead"] = {
            oid: format(r.queue_ahead, "f") for oid, r in sorted(self.resting.items())
        }
        return base
