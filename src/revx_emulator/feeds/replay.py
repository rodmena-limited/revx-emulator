"""Replay recorded tapes with their timestamps.

Sources under ``replay_dir`` (searched recursively):
  * ``*.jsonl`` - one JSON row per line (the recorder's spill format);
  * datashard tables (a directory holding ``metadata/``) - read through ``datashard`` when it
    is installed (``pip install revx-emulator[replay]``); otherwise reported and skipped.
Rows are classified by shape: L2 rows (``bid_px_1`` + ``px_step``, the lake codec), Redis
``book_payload`` rows (``bids`` ladder lists) and trade rows (``price``/``quantity``/``side``
with ``ts`` or ``timestamp``). Every row needs ``symbol`` (``BTC-USD`` or ``BTC/USD``).

Time mapping: the tape starts at the first row's timestamp when the feed starts; emulator time
``now`` maps to ``tape_start + (now - started) * speed``; a pump emits every row at or before
that point, oldest first. When the tape is exhausted the feed reports ``exhausted``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

from revx_emulator.feeds.base import FeedUpdate, Print, Snapshot
from revx_emulator.feeds.l2codec import CodecError, decode_l2_row, decode_ladder, is_l2_row


def _pair(row: Mapping[str, Any]) -> str:
    sym = str(row.get("symbol") or "")
    if not sym:
        raise CodecError("row without symbol")
    return sym.replace("-", "/").upper()


def _ts(row: Mapping[str, Any], *keys: str) -> int:
    for key in keys:
        value = row.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    raise CodecError(f"row without a timestamp ({', '.join(keys)})")


def classify(row: Mapping[str, Any]) -> tuple[int, str, Snapshot | Print]:
    """``(timestamp, pair, Snapshot|Print)`` for one tape row."""
    pair = _pair(row)
    if is_l2_row(row):
        ts = _ts(row, "recv_ts", "metadata_ts", "req_ts")
        bids, asks = decode_l2_row(row)
        return ts, pair, Snapshot(pair, bids, asks, ts, row.get("metadata_region"))
    if "bids" in row and "asks" in row:
        ts = _ts(row, "recv_ts", "metadata_ts", "req_ts", "timestamp")
        bids = decode_ladder(row["bids"], "buy")
        asks = decode_ladder(row["asks"], "sell")
        return ts, pair, Snapshot(pair, bids, asks, ts, row.get("metadata_region"))
    if "price" in row and "quantity" in row:
        ts = _ts(row, "ts", "timestamp", "tdt")
        return (
            ts,
            pair,
            Print(
                id=str(row.get("id") or row.get("tid") or f"{pair}:{ts}"),
                price=Decimal(str(row["price"])),
                quantity=Decimal(str(row["quantity"])),
                timestamp=ts,
                side=str(row.get("side", "buy")).lower(),
            ),
        )
    raise CodecError("row is neither a book nor a trade")


def _iter_jsonl(path: Path) -> Iterator[Mapping[str, Any]]:
    with path.open("rb") as fh:
        for line in fh:
            line = line.strip()
            if line:
                row = json.loads(line)
                if isinstance(row, Mapping):
                    yield row


def _iter_datashard(path: Path) -> Iterator[Mapping[str, Any]]:
    try:
        import datashard
    except ImportError as exc:  # pragma: no cover - depends on the optional extra
        raise CodecError(f"datashard not installed, cannot read {path}") from exc
    table = datashard.load_table(str(path))
    rows: list[Mapping[str, Any]] = table.read_all().to_pylist()
    yield from rows


def load_tape(root: Path) -> tuple[list[tuple[int, str, Snapshot | Print]], list[str]]:
    """Every classified row under ``root`` sorted by time (stable), plus skipped-source notes."""
    if not root.is_dir():
        raise FileNotFoundError(f"replay dir not found: {root}")
    rows: list[tuple[int, str, Snapshot | Print]] = []
    notes: list[str] = []
    sources: list[tuple[Path, str]] = [(p, "jsonl") for p in sorted(root.rglob("*.jsonl"))]
    sources += [(p.parent, "datashard") for p in sorted(root.rglob("metadata")) if p.is_dir()]
    for path, kind in sources:
        try:
            for row in _iter_jsonl(path) if kind == "jsonl" else _iter_datashard(path):
                try:
                    rows.append(classify(row))
                except CodecError as exc:
                    notes.append(f"{path.name}: skipped row ({exc})")
        except (CodecError, OSError, ValueError) as exc:
            notes.append(f"{path}: {exc}")
    rows.sort(key=lambda r: r[0])
    return rows, notes


class ReplayFeed:
    name = "replay"

    def __init__(self, replay_dir: Path, *, speed: float = 1.0) -> None:
        self.replay_dir = replay_dir
        self.speed = speed
        self.rows, self.notes = load_tape(replay_dir)
        self._pos = 0
        self._started_ms: int | None = None
        self.tape_start = self.rows[0][0] if self.rows else 0
        self.tape_end = self.rows[-1][0] if self.rows else 0

    async def start(self, now_ms: int) -> None:
        self._started_ms = now_ms

    async def close(self) -> None:
        return None

    @property
    def exhausted(self) -> bool:
        return self._pos >= len(self.rows)

    def tape_now(self, now_ms: int) -> int:
        if self._started_ms is None:
            self._started_ms = now_ms
        return self.tape_start + int((now_ms - self._started_ms) * self.speed)

    async def pump(self, now_ms: int) -> FeedUpdate:
        update = FeedUpdate()
        limit = self.tape_now(now_ms)
        while self._pos < len(self.rows) and self.rows[self._pos][0] <= limit:
            _, pair, item = self.rows[self._pos]
            self._pos += 1
            if isinstance(item, Snapshot):
                update.books[pair] = item
            else:
                update.prints.setdefault(pair, []).append(item)
        return update

    def describe(self) -> dict[str, Any]:
        return {
            "kind": self.name,
            "replay_dir": str(self.replay_dir),
            "speed": self.speed,
            "rows": len(self.rows),
            "position": self._pos,
            "exhausted": self.exhausted,
            "tape_start": self.tape_start,
            "tape_end": self.tape_end,
            "notes": self.notes[:20],
        }
