"""Feed contract shared by every source and by the matching engine.

A feed is pumped with the emulator's clock (``pump(now_ms)``) and answers with whatever
happened since the previous pump: full book snapshots and new tape prints, oldest first.
Prices and quantities are ``Decimal``; symbols are pairs in response spelling (``BTC/USD``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Protocol


@dataclass(frozen=True)
class Level:
    price: Decimal
    quantity: Decimal
    count: int = 1


@dataclass(frozen=True)
class Print:
    id: str  # dashed UUID (the venue's canonical form)
    price: Decimal
    quantity: Decimal
    timestamp: int
    side: str  # buy | sell (aggressor)


@dataclass(frozen=True)
class Snapshot:
    """Bids and asks BEST FIRST (bids descending, asks ascending)."""

    pair: str
    bids: tuple[Level, ...]
    asks: tuple[Level, ...]
    timestamp: int
    region: str | None = None

    @property
    def best_bid(self) -> Decimal | None:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> Decimal | None:
        return self.asks[0].price if self.asks else None

    @property
    def mid(self) -> Decimal | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return (self.best_bid + self.best_ask) / 2

    def displayed(self, side: str, price: Decimal) -> Decimal:
        """Quantity resting at exactly ``price`` on ``side`` (0 when the level is absent)."""
        for level in self.bids if side == "buy" else self.asks:
            if level.price == price:
                return level.quantity
        return Decimal(0)


@dataclass
class FeedUpdate:
    books: dict[str, Snapshot] = field(default_factory=dict)  # pair -> latest snapshot
    prints: dict[str, list[Print]] = field(default_factory=dict)  # pair -> oldest first

    @property
    def empty(self) -> bool:
        return not self.books and not any(self.prints.values())


class Feed(Protocol):
    name: str

    async def start(self, now_ms: int) -> None: ...

    async def pump(self, now_ms: int) -> FeedUpdate: ...

    async def close(self) -> None: ...

    def describe(self) -> dict[str, Any]: ...


def sort_levels(levels: list[Level], side: str) -> tuple[Level, ...]:
    """Best first: bids descending, asks ascending; duplicate prices merged."""
    merged: dict[Decimal, Level] = {}
    for level in levels:
        if level.quantity <= 0:
            continue
        prev = merged.get(level.price)
        merged[level.price] = (
            level
            if prev is None
            else Level(level.price, prev.quantity + level.quantity, prev.count + level.count)
        )
    ordered = sorted(merged.values(), key=lambda lv: lv.price, reverse=(side == "buy"))
    return tuple(ordered)
