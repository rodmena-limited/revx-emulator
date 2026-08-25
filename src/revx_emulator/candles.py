"""Public candles: window validation (measured 1000-candle cap) and OHLCV aggregation from the tape.

Row shape follows the venue's documented example: ``{start, open, high, low, close, volume}``
(start = bucket start in epoch ms; prices/volume as strings). The row shape has NOT been
byte-verified against a real response yet (the recorded sample is the limit error).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from revx_emulator.errors import MSG_CANDLE_WINDOW_LIMIT, VenueError

MAX_CANDLES = 1000
MS_PER_MINUTE = 60_000


@dataclass(frozen=True)
class Window:
    interval_ms: int
    since_ms: int
    until_ms: int

    @property
    def candles(self) -> int:
        span = self.until_ms - self.since_ms
        return -(-span // self.interval_ms)  # ceil


def resolve_window(
    interval_min: int | None, since_ms: int | None, until_ms: int | None, now_ms: int
) -> Window:
    """Validate query parameters and apply defaults (defaults are assumptions, see README)."""
    interval = 60 if interval_min is None else interval_min
    if interval <= 0:
        raise VenueError(400, "Invalid interval")
    interval_ms = interval * MS_PER_MINUTE
    until = now_ms if until_ms is None else until_ms
    since = until - MAX_CANDLES * interval_ms if since_ms is None else since_ms
    if since < 0 or until <= since:
        raise VenueError(400, "Invalid candle window")
    window = Window(interval_ms, since, until)
    if window.candles > MAX_CANDLES:
        raise VenueError(400, MSG_CANDLE_WINDOW_LIMIT)
    return window


def build_candles(trades: Iterable[dict[str, Any]], window: Window) -> list[dict[str, Any]]:
    """Aggregate a newest-first tape into ascending OHLCV buckets; empty buckets are omitted.

    Same-millisecond prints keep the venue's sequence (stable sort of the reversed tape)."""
    buckets: dict[int, list[tuple[Decimal, Decimal]]] = {}
    chronological = sorted(reversed(list(trades)), key=lambda t: int(t["timestamp"]))
    for t in chronological:
        ts = int(t["timestamp"])
        if ts < window.since_ms or ts >= window.until_ms:
            continue
        start = ts - (ts - window.since_ms) % window.interval_ms
        buckets.setdefault(start, []).append((Decimal(t["price"]), Decimal(t["quantity"])))

    rows: list[dict[str, Any]] = []
    for start in sorted(buckets):
        fills = buckets[start]  # already chronological
        prices = [p for p, _ in fills]
        volume = sum((q for _, q in fills), Decimal(0))
        rows.append(
            {
                "start": start,
                "open": format(prices[0], "f"),
                "high": format(max(prices), "f"),
                "low": format(min(prices), "f"),
                "close": format(prices[-1], "f"),
                "volume": format(volume, "f"),
            }
        )
    return rows
