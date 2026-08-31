"""The PREDATORY fill model: the missing toxic-flow simulator.

Built for crypto-trader's adversarial survival plan (their ticket #126, plan B3). The
three existing models are NEUTRAL - fills arrive when the tape happens to cross or print
through a resting order, indifferent to what happens next. Real adverse selection is not
neutral: the counterparty who lifts a passive quote is disproportionately the one who
knows the price is about to move. This model is that counterparty, distilled:

* a resting BUY fills exactly when the NEXT observed mid move is DOWN by at least
  ``move_bps``; a resting SELL exactly when it is UP - every fill is immediately followed
  by an adverse move, by construction (the fill is stamped at the moment the move lands,
  which is the streaming equivalent of "hit just before it");
* nothing else fills, ever: no benign crossings, no prints - a strategy that shows
  positive markout against THIS model has no edge, it has a bug in the harness.

Deterministic (no RNG): same feed + same request script -> same fills.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from revx_emulator.feeds.base import Print, Snapshot
from revx_emulator.fills.base import BaseModel, ModelFill

BPS = Decimal(10_000)


class PredatoryModel(BaseModel):
    name = "predatory"

    def __init__(self, move_bps: float = 1.0) -> None:
        super().__init__()
        self.move_bps = Decimal(str(move_bps))
        self._last_mid: dict[str, Decimal] = {}

    def reset(self) -> None:
        super().reset()
        self._last_mid.clear()

    def _mid(self, snapshot: Snapshot) -> Decimal | None:
        if snapshot.best_bid is None or snapshot.best_ask is None:
            return None
        return (snapshot.best_bid + snapshot.best_ask) / 2

    def on_book(self, pair: str, snapshot: Snapshot, now_ms: int) -> list[ModelFill]:
        fills: list[ModelFill] = []
        mid = self._mid(snapshot)
        if mid is None:
            return fills
        prev = self._last_mid.get(pair)
        self._last_mid[pair] = mid
        if prev is None or prev <= 0:
            return fills
        move = (mid - prev) / prev * BPS
        if move <= -self.move_bps:
            hurt = "buy"  # the market fell: whoever held the bid just bought the top
        elif move >= self.move_bps:
            hurt = "sell"
        else:
            return fills
        for r in self._by_pair(pair):
            if r.side == hurt:
                fill = self._fill(r, r.leaves, now_ms, "predatory")
                if fill is not None:
                    fills.append(fill)
        return fills

    def on_prints(self, pair: str, prints: Any) -> list[ModelFill]:
        """Prints never fill here: the ONLY counterparty is the predator."""
        del pair, prints
        return []

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "resting": len(self.resting), "move_bps": float(self.move_bps)}


__all__ = ["PredatoryModel", "Print"]
