"""Fill-model contract. Each model keeps its OWN view of every resting order (``leaves``,
queue position) so the three models can run side by side on the same feed; only the active
one's fills reach the ledger. Fill prices are always the order's own price (maker)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

from revx_emulator.feeds.base import Print, Snapshot


@dataclass(frozen=True)
class ModelFill:
    order_id: str
    pair: str
    side: str
    price: Decimal
    quantity: Decimal
    ts: int
    reason: str  # trade_through | at_price | crossed | intensity


@dataclass
class Resting:
    order_id: str
    pair: str
    side: str
    price: Decimal
    leaves: Decimal
    placed_ts: int
    queue_ahead: Decimal = Decimal(0)
    displayed: Decimal = Decimal(0)
    last_ts: int = 0

    def crossed_by(self, snapshot: Snapshot) -> bool:
        """The opposite touch is at or through our price: we would have been hit."""
        if self.side == "buy":
            return snapshot.best_ask is not None and snapshot.best_ask <= self.price
        return snapshot.best_bid is not None and snapshot.best_bid >= self.price

    def through(self, p: Print) -> bool:
        return p.price < self.price if self.side == "buy" else p.price > self.price

    def at_price(self, p: Print) -> bool:
        return p.price == self.price


class FillModel(Protocol):
    name: str

    def on_place(self, resting: Resting, snapshot: Snapshot | None) -> None: ...

    def on_cancel(self, order_id: str) -> None: ...

    def on_book(self, pair: str, snapshot: Snapshot, now_ms: int) -> list[ModelFill]: ...

    def on_prints(self, pair: str, prints: Iterable[Print]) -> list[ModelFill]: ...

    def on_time(self, pair: str, snapshot: Snapshot | None, now_ms: int) -> list[ModelFill]: ...

    def describe(self) -> dict[str, Any]: ...


class BaseModel:
    """Shared bookkeeping: the resting set, crossing fills, and the fill record."""

    name = "base"

    def __init__(self) -> None:
        self.resting: dict[str, Resting] = {}

    def reset(self) -> None:
        self.resting.clear()

    def on_place(self, resting: Resting, snapshot: Snapshot | None) -> None:
        self.resting[resting.order_id] = resting

    def on_cancel(self, order_id: str) -> None:
        self.resting.pop(order_id, None)

    def _fill(self, r: Resting, qty: Decimal, ts: int, reason: str) -> ModelFill | None:
        qty = min(qty, r.leaves)
        if qty <= 0:
            return None
        r.leaves -= qty
        if r.leaves <= 0:
            self.resting.pop(r.order_id, None)
        return ModelFill(r.order_id, r.pair, r.side, r.price, qty, ts, reason)

    def _by_pair(self, pair: str) -> list[Resting]:
        """Best price first (highest bids, lowest asks), then placement order."""
        rows = [r for r in self.resting.values() if r.pair == pair]
        rows.sort(key=lambda r: (-r.price if r.side == "buy" else r.price, r.placed_ts))
        return rows

    def on_book(self, pair: str, snapshot: Snapshot, now_ms: int) -> list[ModelFill]:
        fills: list[ModelFill] = []
        for r in self._by_pair(pair):
            if r.crossed_by(snapshot):
                fill = self._fill(r, r.leaves, now_ms, "crossed")
                if fill is not None:
                    fills.append(fill)
        return fills

    def on_time(self, pair: str, snapshot: Snapshot | None, now_ms: int) -> list[ModelFill]:
        return []

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "resting": len(self.resting)}
