"""In-memory market state seeded from recorded venue fixtures.

Fixture directory layout (all files are verbatim venue responses unless noted):
  pairs.json                  GET /1.0/public/configuration/pairs (dict keyed 'BTC/USD')
  currencies.json             GET /1.0/public/configuration/currencies (synthesised, see README)
  order_book_<SYM>[_<REGION>].json  GET /2.0/public/order-book/<SYM> (asks DESCENDING as sent)
  trades_<SYM>.json           GET /1.0/public/trades/all?symbol=<SYM> (newest first)
<SYMBOL> is the hyphenated path form (BTC-USD). A book file without a region seeds both regions.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import Any

from revx_emulator.config import REGIONS

Level = dict[str, Any]
Trade = dict[str, Any]


@dataclass
class Book:
    asks: list[Level]  # descending price, exactly as the venue sends
    bids: list[Level]  # descending price

    def top(self, limit: int | None) -> Book:
        if limit is None:
            return Book(list(self.asks), list(self.bids))
        # best asks are the LOWEST prices, i.e. the tail of the descending list
        return Book(
            self.asks[-limit:] if limit < len(self.asks) else list(self.asks), self.bids[:limit]
        )


def path_symbol_to_pair(symbol: str) -> str:
    """'BTC-USD' (path/query form) -> 'BTC/USD' (response form)."""
    return symbol.replace("-", "/")


def pair_to_path_symbol(pair: str) -> str:
    return pair.replace("/", "-")


def encode_cursor(timestamp_ms: int, trade_id: str) -> str:
    """Measured: next_cursor = base64('date=<ts_ms>;id=<trade id>') of the last row returned."""
    return base64.b64encode(f"date={timestamp_ms};id={trade_id}".encode()).decode()


def decode_cursor(cursor: str) -> tuple[int, str]:
    try:
        text = base64.b64decode(cursor, validate=True).decode()
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise ValueError("invalid cursor") from exc
    parts = dict(p.split("=", 1) for p in text.split(";") if "=" in p)
    if not parts.get("date", "").isdigit() or not parts.get("id"):
        raise ValueError("invalid cursor")
    return int(parts["date"]), parts["id"]


def _after_cursor(rows: list[Trade], cursor: tuple[int, str]) -> list[Trade]:
    """Rows strictly after the cursor row in venue order. Same-millisecond prints are ordered by
    the venue's own sequence (not by id), so position wins; an unknown id falls back to time."""
    ts, trade_id = cursor
    for i, t in enumerate(rows):
        if int(t["timestamp"]) == ts and str(t["id"]) == trade_id:
            return rows[i + 1 :]
    return [t for t in rows if int(t["timestamp"]) < ts]


@dataclass
class MarketState:
    fixtures_dir: Path
    pairs: dict[str, dict[str, Any]] = field(default_factory=dict)
    pairs_raw: bytes = b""
    currencies_raw: bytes = b""
    books: dict[str, dict[str, Book]] = field(default_factory=dict)  # pair -> region -> Book
    trades: dict[str, list[Trade]] = field(default_factory=dict)  # pair -> newest first
    loaded: bool = False
    load_error: str | None = None
    loaded_at_ms: int | None = None
    reset_count: int = 0

    # -- loading --------------------------------------------------------------------------
    def load(self, now_ms: int) -> None:
        try:
            self._load_files()
        except Exception as exc:
            self.loaded = False
            self.load_error = f"{type(exc).__name__}: {exc}"
            return
        self.loaded = True
        self.load_error = None
        self.loaded_at_ms = now_ms

    def reset(self, now_ms: int) -> None:
        self.reset_count += 1
        self.load(now_ms)

    def _load_files(self) -> None:
        root = self.fixtures_dir
        if not root.is_dir():
            raise FileNotFoundError(f"fixtures dir not found: {root}")
        pairs_raw = (root / "pairs.json").read_bytes()
        pairs = json.loads(pairs_raw)
        if not isinstance(pairs, dict) or not pairs:
            raise ValueError("pairs.json must be a non-empty object keyed by 'BASE/QUOTE'")
        currencies_path = root / "currencies.json"
        currencies_raw = currencies_path.read_bytes() if currencies_path.exists() else b"{}"

        books: dict[str, dict[str, Book]] = {}
        for path in sorted(root.glob("order_book_*.json")):
            stem = path.stem.removeprefix("order_book_")
            sym, _, region = stem.partition("_")
            pair = path_symbol_to_pair(sym)
            if pair not in pairs:
                raise ValueError(f"{path.name}: {pair} is not in pairs.json")
            data = json.loads(path.read_bytes())["data"]
            book = Book(asks=list(data["asks"]), bids=list(data["bids"]))
            _check_descending(book, path.name)
            targets = [region] if region else list(REGIONS)
            for r in targets:
                if r not in REGIONS:
                    raise ValueError(f"{path.name}: unknown region {r}")
                books.setdefault(pair, {})[r] = Book(list(book.asks), list(book.bids))

        trades: dict[str, list[Trade]] = {}
        for path in sorted(root.glob("trades_*.json")):
            pair = path_symbol_to_pair(path.stem.removeprefix("trades_"))
            if pair not in pairs:
                raise ValueError(f"{path.name}: {pair} is not in pairs.json")
            rows = list(json.loads(path.read_bytes())["data"])
            stamps = [int(t["timestamp"]) for t in rows]
            if any(a < b for a, b in pairwise(stamps)):
                raise ValueError(
                    f"{path.name}: trades must be newest first as the venue sends them"
                )
            trades[pair] = (
                rows  # venue order preserved: same-millisecond prints keep their sequence
            )

        self.pairs, self.pairs_raw, self.currencies_raw = pairs, pairs_raw, currencies_raw
        self.books, self.trades = books, trades

    # -- queries --------------------------------------------------------------------------
    def resolve_pair(self, symbol: str) -> str | None:
        pair = path_symbol_to_pair(symbol)
        return pair if pair in self.pairs else None

    def book(self, pair: str, region: str, limit: int | None = None) -> Book | None:
        regions = self.books.get(pair)
        if not regions or region not in regions:
            return None
        return regions[region].top(limit)

    def trades_page(
        self,
        pair: str,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        cursor: tuple[int, str] | None = None,
        limit: int = 200,
    ) -> tuple[list[Trade], str | None]:
        rows = self.trades.get(pair, [])
        if cursor is not None:
            rows = _after_cursor(rows, cursor)
        if start_ms is not None:
            rows = [t for t in rows if int(t["timestamp"]) >= start_ms]
        if end_ms is not None:
            rows = [t for t in rows if int(t["timestamp"]) <= end_ms]
        page = rows[:limit]
        next_cursor = None
        # Measured: a full page (200 rows, limit 200) carried next_cursor. What the venue does
        # on the last partial page is unrecorded; we omit it there so pagination terminates.
        if page and len(page) == limit:
            last = page[-1]
            next_cursor = encode_cursor(int(last["timestamp"]), str(last["id"]))
        return page, next_cursor

    def symbols(self) -> list[str]:
        return sorted(set(self.books) | set(self.trades))

    def summary(self) -> dict[str, Any]:
        per_symbol: dict[str, Any] = {}
        for pair in self.symbols():
            regions = self.books.get(pair, {})
            per_symbol[pair] = {
                "regions": {
                    r: {
                        "best_bid": b.bids[0]["price"] if b.bids else None,
                        "best_ask": b.asks[-1]["price"] if b.asks else None,
                        "levels": {"bids": len(b.bids), "asks": len(b.asks)},
                    }
                    for r, b in regions.items()
                },
                "trades": len(self.trades.get(pair, [])),
            }
        return {
            "loaded": self.loaded,
            "load_error": self.load_error,
            "loaded_at": self.loaded_at_ms,
            "reset_count": self.reset_count,
            "fixtures_dir": str(self.fixtures_dir),
            "pairs": len(self.pairs),
            "symbols": per_symbol,
        }


def _check_descending(book: Book, name: str) -> None:
    from decimal import Decimal

    for side in ("asks", "bids"):
        prices: Sequence[Decimal] = [Decimal(level["price"]) for level in getattr(book, side)]
        if any(a <= b for a, b in pairwise(prices)):
            raise ValueError(f"{name}: {side} must be strictly descending as the venue sends them")
