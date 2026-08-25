"""Public tickers synthesised from the seeded book and tape.

Row shape follows the venue's TypeScript client (``types/market.ts`` ``Ticker``):
``symbol, bid, ask, mid, last_price, low_24h, high_24h, price_change_24h, volume_24h``.
The 24h statistics are computed over whatever tape is seeded (the recorded samples cover
~40 minutes), so they are self-consistent but not a 24h figure. Not yet byte-verified
against a real response (the recorded sample is the "No such pair" error).
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from revx_emulator.state import Book, Trade


def ticker_row(pair: str, quote_step: str, book: Book, tape: list[Trade]) -> dict[str, Any] | None:
    if not book.bids or not book.asks:
        return None
    bid = Decimal(book.bids[0]["price"])
    ask = Decimal(book.asks[-1]["price"])  # best ask = lowest = last of the descending list
    step = Decimal(quote_step)
    mid = ((bid + ask) / 2).quantize(step, rounding=ROUND_HALF_UP)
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
    }
