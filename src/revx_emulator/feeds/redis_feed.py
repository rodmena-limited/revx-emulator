"""Read the crypto-trader recorder's Redis fan-out (db2, prefix ``ct:``); never the venue.

Keys (``crypto_trader.data.recorder.naming``):
  ``ct:md:book:<SYM>``     last book (TTL 3 s)  - ``book_payload``: ``bids``/``asks`` ladders
                           as ``[price, quantity, count]`` strings, ``run_id``, ``seq``,
                           ``recv_ts``, ``origin`` (``<source>@<venue host>``)
  ``ct:stream:book:<SYM>`` capped stream of the same payloads (field ``j``)
  ``ct:md:trades:<SYM>``   last 200 prints ``{id, price, quantity, side, ts}``
  ``ct:md:origin``         which recorder owns the streams
  ``ct:hb:recorder``       recorder heartbeat (ms)
``<SYM>`` is the path spelling (``BTC-USD``). Stream entries from other runs are ignored:
the ``run_id`` on the last-value key names the live run. A missing last-value key means the
recorder is dead (its 3-s TTL expired) and nothing is served for that symbol.
"""

from __future__ import annotations

import contextlib
import json
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError

from revx_emulator.feeds.base import FeedUpdate, Print, Snapshot
from revx_emulator.feeds.l2codec import CodecError, decode_ladder
from revx_emulator.feeds.replay import classify

KEY_PREFIX = "ct:"
ORIGIN_KEY = "ct:md:origin"
HEARTBEAT_KEY = "ct:hb:recorder"
STREAM_FIELD = "j"


def book_key(symbol: str) -> str:
    return f"{KEY_PREFIX}md:book:{symbol}"


def trades_key(symbol: str) -> str:
    return f"{KEY_PREFIX}md:trades:{symbol}"


def book_stream(symbol: str) -> str:
    return f"{KEY_PREFIX}stream:book:{symbol}"


def _text(value: Any) -> str | None:
    if value is None:
        return None
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)


def parse_book(symbol: str, payload: dict[str, Any]) -> Snapshot:
    pair = symbol.replace("-", "/")
    ts = payload.get("recv_ts") or payload.get("metadata_ts") or 0
    return Snapshot(
        pair,
        decode_ladder(payload.get("bids") or [], "buy"),
        decode_ladder(payload.get("asks") or [], "sell"),
        int(ts),
        payload.get("metadata_region"),
    )


class RedisFeed:
    name = "redis"

    def __init__(self, url: str, symbols: tuple[str, ...], *, client: Redis | None = None) -> None:
        self.url = url
        self.symbols = tuple(s.replace("/", "-").upper() for s in symbols)
        self._r: Redis = client if client is not None else Redis.from_url(url)
        self._run_id: dict[str, str] = {}
        self._last_seq: dict[str, int] = {}
        self._stream_pos: dict[str, str] = {}
        self._seen_prints: dict[str, set[str]] = {s: set() for s in self.symbols}
        self.origin: str | None = None
        self.heartbeat_ms: int | None = None
        self.errors = 0
        self.last_error: str | None = None
        self.pumps = 0
        self.books_applied = 0
        self.prints_applied = 0

    async def start(self, now_ms: int) -> None:
        return None  # the engine's first advance reads the keys; nothing to warm up

    async def close(self) -> None:
        with contextlib.suppress(RedisError, OSError):
            await self._r.aclose()

    async def pump(self, now_ms: int) -> FeedUpdate:
        update = FeedUpdate()
        self.pumps += 1
        try:
            self.origin = _text(await self._r.get(ORIGIN_KEY))
            hb = _text(await self._r.get(HEARTBEAT_KEY))
            self.heartbeat_ms = int(hb) if hb and hb.isdigit() else None
            for symbol in self.symbols:
                await self._pump_symbol(symbol, update)
        except (RedisError, OSError, ValueError, CodecError) as exc:
            self.errors += 1
            self.last_error = f"{type(exc).__name__}: {exc}"[:200]
        return update

    async def _pump_symbol(self, symbol: str, update: FeedUpdate) -> None:
        pair = symbol.replace("-", "/")
        raw = _text(await self._r.get(book_key(symbol)))
        if raw is not None:
            payload = json.loads(raw)
            run_id = str(payload.get("run_id") or "")
            if self._run_id.get(symbol) != run_id:
                # recorder restart: seq starts again at 1, so the old high-water mark must go
                self._run_id[symbol] = run_id
                self._stream_pos.pop(symbol, None)
                self._last_seq.pop(symbol, None)
            seq = int(payload.get("seq") or 0)
            streamed = await self._drain_stream(symbol, run_id, update)
            if streamed:
                self._last_seq[symbol] = max(seq, self._last_seq.get(symbol, 0))
            elif seq != self._last_seq.get(symbol):
                update.books[pair] = parse_book(symbol, payload)
                self.books_applied += 1
                self._last_seq[symbol] = seq
        raw_trades = _text(await self._r.get(trades_key(symbol)))
        if raw_trades is not None:
            rows = json.loads(raw_trades)
            fresh: list[Print] = []
            seen = self._seen_prints[symbol]
            for row in rows if isinstance(rows, list) else []:
                if not isinstance(row, dict):
                    continue
                _, _, item = classify({**row, "symbol": symbol})
                if isinstance(item, Print) and item.id not in seen:
                    seen.add(item.id)
                    fresh.append(item)
            if len(seen) > 5_000:
                seen.intersection_update({p.id for p in fresh})
            if fresh:
                fresh.sort(key=lambda p: (p.timestamp, p.id))
                update.prints.setdefault(pair, []).extend(fresh)
                self.prints_applied += len(fresh)

    async def _drain_stream(self, symbol: str, run_id: str, update: FeedUpdate) -> bool:
        """Apply every stream entry of ``run_id`` after our position; True when any applied.
        The first read of a stream starts at ``$`` semantics: only the last entry, so a fresh
        emulator does not replay the whole 20k-entry buffer."""
        stream = book_stream(symbol)
        pos = self._stream_pos.get(symbol)
        if pos is None:
            last: Any = await self._r.xrevrange(stream, count=1)
            if not last:
                return False
            self._stream_pos[symbol] = _text(last[0][0]) or "0-0"
            return False
        entries: Any = await self._r.xread({stream: pos}, count=500)
        applied = False
        for _, items in entries or []:
            for entry_id, fields in items:
                self._stream_pos[symbol] = _text(entry_id) or pos
                raw = None
                if isinstance(fields, dict):
                    raw = fields.get(STREAM_FIELD, fields.get(STREAM_FIELD.encode()))
                text = _text(raw)
                if text is None:
                    continue
                payload = json.loads(text)
                if str(payload.get("run_id") or "") != run_id:
                    continue
                seq = int(payload.get("seq") or 0)
                if seq <= self._last_seq.get(symbol, -1):
                    continue
                update.books[symbol.replace("-", "/")] = parse_book(symbol, payload)
                self._last_seq[symbol] = seq
                self.books_applied += 1
                applied = True
        return applied

    def describe(self) -> dict[str, Any]:
        return {
            "kind": self.name,
            "symbols": list(self.symbols),
            "origin": self.origin,
            "heartbeat_ms": self.heartbeat_ms,
            "run_ids": dict(self._run_id),
            "pumps": self.pumps,
            "books_applied": self.books_applied,
            "prints_applied": self.prints_applied,
            "errors": self.errors,
            "last_error": self.last_error,
        }
