"""Tickers synthesised from the book and tape.

Row shape recorded 2026-08-25 (revx-client ``tests/fixtures/tickers_uk.json`` /
``auth_tickers.json``): ``symbol, bid, ask, mid, last_price, low_24h, high_24h,
price_change_24h, volume_24h, quote_volume_24h`` (``""`` on the live venue) and, on the PUBLIC
endpoint only, ``region``. The 24h statistics are computed over the last 24 h of whatever tape
is loaded, so they are self-consistent but only as deep as the tape.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from revx_emulator.state import Book, Trade

DAY_MS = 86_400_000


def ticker_row(
    pair: str,
    quote_step: str,
    book: Book,
    tape: list[Trade],
    *,
    region: str | None = None,
    now_ms: int | None = None,
) -> dict[str, Any] | None:
    if not book.bids or not book.asks:
        return None
    bid = Decimal(book.bids[0]["price"])
    ask = Decimal(book.asks[-1]["price"])  # best ask = lowest = last of the descending list
    step = Decimal(quote_step)
    mid = ((bid + ask) / 2).quantize(step, rounding=ROUND_HALF_UP)
    if now_ms is not None:
        tape = [t for t in tape if int(t["timestamp"]) >= now_ms - DAY_MS]
    if tape:
        prices = [Decimal(t["price"]) for t in tape]
        last = prices[0]  # newest first
        oldest = prices[-1]
        low, high = min(prices), max(prices)
        volume = sum((Decimal(t["quantity"]) for t in tape), Decimal(0))
        change = last - oldest
    else:
        last = low = high = mid
        volume = Decimal(0)
        change = Decimal(0)
    return {
        "symbol": pair,
        "bid": format(bid, "f"),
        "ask": format(ask, "f"),
        "mid": format(mid, "f"),
        "last_price": format(last, "f"),
        "low_24h": format(low, "f"),
        "high_24h": format(high, "f"),
        "price_change_24h": format(change, "f"),
        "volume_24h": format(volume, "f"),
        "quote_volume_24h": "",
        **({"region": region} if region is not None else {}),
    }
