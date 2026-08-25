"""In-memory market state seeded from recorded venue fixtures.

Fixture directory layout (all files are verbatim venue responses unless noted):
  pairs.json                  GET /1.0/public/configuration/pairs (dict keyed 'BTC/USD')
  currencies.json             GET /1.0/public/configuration/currencies (synthesised, see README)
  order_book_<SYM>[_<REGION>].json  GET /2.0/public/order-book/<SYM> (asks DESCENDING as sent)
  trades_<SYM>.json           GET /1.0/public/trades/all?symbol=<SYM> (newest first)
<SYMBOL> is the hyphenated path form (BTC-USD). A book file without a region seeds both regions.

Regions: the public endpoints serve one book per region; the ACCOUNT is bound to one region
(``account_region``, measured: the UK account's ``/1.0`` book == public ``region=UK``), and that
region's ladder (``snapshots``) is what the matching engine executes against and what the
authenticated market data serves. A region-tagged feed update moves its own region; a region
that has never had its own tagged update mirrors it (so nothing is left on stale fixture data
silently); an untagged update moves both.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from typing import Any

from revx_emulator.config import REGIONS
from revx_emulator.feeds.base import FeedUpdate, Print, Snapshot
from revx_emulator.feeds.base import Level as FeedLevel

Level = dict[str, Any]
Trade = dict[str, Any]
DAY_MS = 86_400_000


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


def print_row(pair: str, p: Print) -> Trade:
    """A feed print in the public wire shape (recorded key order)."""
    return {
        "id": p.id,
        "symbol": pair,
        "price": format(p.price, "f"),
        "quantity": format(p.quantity, "f"),
        "timestamp": p.timestamp,
        "side": p.side,
    }


def book_from_snapshot(snapshot: Snapshot) -> Book:
    """Snapshot (best first) -> venue order: asks DESCENDING, bids descending."""
    asks = [
        {"price": format(lv.price, "f"), "quantity": format(lv.quantity, "f"), "count": lv.count}
        for lv in reversed(snapshot.asks)
    ]
    bids = [
        {"price": format(lv.price, "f"), "quantity": format(lv.quantity, "f"), "count": lv.count}
        for lv in snapshot.bids
    ]
    return Book(asks=asks, bids=bids)


def snapshot_from_book(pair: str, book: Book, ts: int, region: str | None = None) -> Snapshot:
    bids = tuple(
        FeedLevel(Decimal(lv["price"]), Decimal(lv["quantity"]), int(lv.get("count") or 0))
        for lv in book.bids
    )
    asks = tuple(
        FeedLevel(Decimal(lv["price"]), Decimal(lv["quantity"]), int(lv.get("count") or 0))
        for lv in reversed(book.asks)
    )
    return Snapshot(pair, bids, asks, ts, region)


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
    snapshots: dict[str, Snapshot] = field(default_factory=dict)  # pair -> account ladder
    currency_names: dict[str, str] = field(default_factory=dict)
    account_region: str = "UK"
    fed_regions: dict[str, set[str]] = field(default_factory=dict)  # pair -> tagged updates
    tape_cap: int = 20_000
    feed_updates: int = 0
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
        currencies = json.loads(currencies_raw) if currencies_raw.strip() else {}
        self.currency_names = {
            code: str(row.get("name") or code)
            for code, row in currencies.items()
            if isinstance(row, dict)
        }
        self.snapshots = {}
        self.fed_regions = {}
        self.feed_updates = 0
        for pair, regions in books.items():
            region = self.account_region if self.account_region in regions else next(iter(regions))
            self.snapshots[pair] = snapshot_from_book(
                pair, regions[region], self.loaded_at_ms or 0, region
            )

    # -- feed ---------------------------------------------------------------------------
    def apply_update(self, update: FeedUpdate) -> list[str]:
        """Books replace the region's ladder (see the module docstring for which regions a
        tagged/untagged update moves); prints are prepended to the tape, newest first,
        de-duplicated by id, capped at ``tape_cap``. Returns the pairs whose ACCOUNT ladder
        (``snapshots``, the one the engine matches on) moved."""
        moved: list[str] = []
        for pair, snapshot in update.books.items():
            if pair not in self.pairs:
                continue
            book = book_from_snapshot(snapshot)
            fed = self.fed_regions.setdefault(pair, set())
            if snapshot.region in REGIONS:
                fed.add(snapshot.region)
                targets = [r for r in REGIONS if r == snapshot.region or r not in fed]
            else:
                targets = list(REGIONS)
            regions = self.books.setdefault(pair, {})
            for r in targets:
                regions[r] = Book(list(book.asks), list(book.bids))
            if self.account_region in targets:
                self.snapshots[pair] = snapshot
                moved.append(pair)
            self.feed_updates += 1
        for pair, prints in update.prints.items():
            if pair not in self.pairs or not prints:
                continue
            tape = self.trades.setdefault(pair, [])
            known = {str(t["id"]) for t in tape[: len(prints) * 4]}
            fresh = [print_row(pair, p) for p in prints if p.id not in known]
            fresh.sort(key=lambda t: int(t["timestamp"]), reverse=True)
            tape[:0] = fresh
            del tape[self.tape_cap :]
            self.feed_updates += 1
        return moved

    def snapshot(self, pair: str) -> Snapshot | None:
        return self.snapshots.get(pair)

    def quote_step(self, pair: str) -> Decimal:
        return Decimal(str(self.pairs[pair].get("quote_step", "0.01")))

    def base_step(self, pair: str) -> Decimal:
        return Decimal(str(self.pairs[pair].get("base_step", "0.00000001")))

    # -- queries --------------------------------------------------------------------------
    def resolve_pair(self, symbol: str) -> str | None:
        pair = path_symbol_to_pair(symbol)
        return pair if pair in self.pairs else None

    def book(self, pair: str, region: str, limit: int | None = None) -> Book | None:
        regions = self.books.get(pair)
        if not regions or region not in regions:
            return None
        return regions[region].top(limit)

    def account_book(self, pair: str, limit: int | None = None) -> Book | None:
        """The account's ladder in venue order: exactly what the engine matches against, so
        the authenticated market data can never disagree with the fills."""
        snapshot = self.snapshots.get(pair)
        if snapshot is None:
            return None
        return book_from_snapshot(snapshot).top(limit)

    def trades_page(
        self,
        pair: str,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        cursor: tuple[int, str] | None = None,
        limit: int = 200,
        floor_ms: int | None = None,
    ) -> tuple[list[Trade], str | None]:
        """Window ``[start_ms, end_ms)`` (measured: explicit windows are half-open). ``floor_ms``
        reproduces the venue quirk that a cursor-only walk without ``start_date`` ends after
        ~24 h: rows older than the floor are dropped and the cursor stops."""
        rows = self.trades.get(pair, [])
        if cursor is not None:
            rows = _after_cursor(rows, cursor)
        if start_ms is not None:
            rows = [t for t in rows if int(t["timestamp"]) >= start_ms]
        if end_ms is not None:
            rows = [t for t in rows if int(t["timestamp"]) < end_ms]
        if floor_ms is not None:
            rows = [t for t in rows if int(t["timestamp"]) >= floor_ms]
        page = rows[:limit]
        next_cursor = None
        # Measured: a full page (200 rows, limit 200) carried next_cursor. What the venue does
        # on the last partial page is unrecorded; None here -> the routes send the "" sentinel.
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
                "account": _account_summary(self.snapshots.get(pair)),
                "fed_regions": sorted(self.fed_regions.get(pair, ())),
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
            "account_region": self.account_region,
            "pairs": len(self.pairs),
            "feed_updates": self.feed_updates,
            "symbols": per_symbol,
        }


def _account_summary(snapshot: Snapshot | None) -> dict[str, Any] | None:
    if snapshot is None:
        return None
    bid, ask = snapshot.best_bid, snapshot.best_ask
    return {
        "region": snapshot.region,
        "best_bid": None if bid is None else format(bid, "f"),
        "best_ask": None if ask is None else format(ask, "f"),
        "timestamp": snapshot.timestamp,
    }


def _check_descending(book: Book, name: str) -> None:
    from decimal import Decimal

    for side in ("asks", "bids"):
        prices: Sequence[Decimal] = [Decimal(level["price"]) for level in getattr(book, side)]
        if any(a <= b for a, b in pairwise(prices)):
            raise ValueError(f"{name}: {side} must be strictly descending as the venue sends them")
