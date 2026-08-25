"""Candles: window validation (measured 1000-candle cap) and OHLCV aggregation from the tape.

Row shape ``{start, open, high, low, close, volume}`` recorded 2026-08-25 on the authenticated
endpoint (revx-client ``tests/fixtures/auth_candles.json``): once the first bucket of the
window has traded, EMPTY buckets are still returned as flat candles (open = high = low =
close = previous close, ``volume`` ``"0.00000000"``) up to the last bucket of the window.
Buckets before the first print of the window are not returned (unrecorded either way).
1-minute history is rolling ~30 days on the venue; deeper for 1-h / 1-d.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from revx_emulator.errors import MSG_CANDLE_WINDOW_LIMIT, VenueError

MAX_CANDLES = 1000
MS_PER_MINUTE = 60_000
DAY_MS = 86_400_000
ZERO_VOLUME = "0.00000000"
HISTORY_DAYS: dict[int, int] = {1: 30}  # interval (minutes) -> rolling history depth


def history_floor(interval_min: int, now_ms: int) -> int | None:
    days = HISTORY_DAYS.get(interval_min)
    return None if days is None else now_ms - days * DAY_MS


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


def build_candles(
    trades: Iterable[dict[str, Any]], window: Window, *, floor_ms: int | None = None
) -> list[dict[str, Any]]:
    """Aggregate a newest-first tape into ascending OHLCV buckets. From the first traded bucket
    on, empty buckets are flat candles (recorded shape); ``floor_ms`` drops older history.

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
    if not buckets:
        return rows
    last_start = window.since_ms + (window.until_ms - 1 - window.since_ms) // window.interval_ms * (
        window.interval_ms
    )
    start = min(buckets)
    close = ""
    while start <= last_start:
        fills = buckets.get(start)
        if fills:  # already chronological
            prices = [p for p, _ in fills]
            volume = sum((q for _, q in fills), Decimal(0))
            close = format(prices[-1], "f")
            row = {
                "start": start,
                "open": format(prices[0], "f"),
                "high": format(max(prices), "f"),
                "low": format(min(prices), "f"),
                "close": close,
                "volume": format(volume, "f"),
            }
        else:
            row = {
                "start": start,
                "open": close,
                "high": close,
                "low": close,
                "close": close,
                "volume": ZERO_VOLUME,
            }
        if floor_ms is None or start >= floor_ms:
            rows.append(row)
        start += window.interval_ms
    return rows
