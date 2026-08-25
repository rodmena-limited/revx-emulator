"""Operator plane: reset, inspect state (keys redacted), advance the feed, push a book/tape."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Request
from starlette.responses import Response

from revx_emulator import __version__
from revx_emulator.auth import redact
from revx_emulator.config import EmulatorConfig
from revx_emulator.errors import VenueError, json_response, no_such_pair
from revx_emulator.faults import FaultState
from revx_emulator.feeds.base import FeedUpdate, Level, Print, Snapshot, sort_levels
from revx_emulator.limits import RateLimiter
from revx_emulator.matching.engine import MatchingEngine
from revx_emulator.state import MarketState

router = APIRouter(prefix="/_admin")


def _parts(request: Request) -> tuple[EmulatorConfig, MarketState, MatchingEngine]:
    return request.app.state.config, request.app.state.market, request.app.state.engine


@router.post("/reset")
async def reset(request: Request) -> Response:
    cfg, market, engine = _parts(request)
    limiter: RateLimiter = request.app.state.limiter
    faults: FaultState = request.app.state.faults
    market.reset(cfg.now_ms())
    engine.reset()
    limiter.reset()
    faults.clear()
    payload = {
        "status": "ok" if market.loaded else "error",
        "load_error": market.load_error,
        "reset_count": market.reset_count,
        "symbols": market.symbols(),
        "timestamp": cfg.now_ms(),
    }
    return json_response(payload, 200 if market.loaded else 503)


@router.get("/state")
async def state(request: Request) -> Response:
    cfg, market, engine = _parts(request)
    limiter: RateLimiter = request.app.state.limiter
    faults: FaultState = request.app.state.faults
    return json_response(
        {
            "emulator": {
                "version": __version__,
                "started_at": request.app.state.started_ms,
                "now": cfg.now_ms(),
            },
            "config": {
                "default_region": cfg.default_region,
                "account_region": cfg.account_region,
                "future_tolerance_ms": cfg.future_tolerance_ms,
                "past_tolerance_ms": cfg.past_tolerance_ms,
                "api_keys": [redact(k) for k in cfg.api_keys],
                "balances": [b.to_wire() for b in cfg.balances],
                "limits": cfg.limits.to_wire(),
                "feed": cfg.feed.to_wire(),
                "engine": cfg.engine.to_wire(),
            },
            "market": market.summary(),
            "engine": engine.state(),
            "limits": limiter.state(cfg.now_ms()),
            "faults": faults.to_wire(),
        }
    )


@router.post("/advance")
async def advance(request: Request) -> Response:
    """Pump the feed once at the current venue time (tests drive a frozen clock with this)."""
    cfg, _, engine = _parts(request)
    result = await engine.advance(cfg.now_ms())
    return json_response({**result, "timestamp": cfg.now_ms()})


def _decimal(value: Any, what: str) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise VenueError(400, f"Invalid {what}: {value!r}") from exc


def _levels(rows: Any, side: str) -> tuple[Level, ...]:
    if rows is None:
        return ()
    if not isinstance(rows, list):
        raise VenueError(400, f"{side} levels must be a list")
    out: list[Level] = []
    for row in rows:
        if isinstance(row, dict):
            price, qty, cnt = row.get("price"), row.get("quantity"), row.get("count", 1)
        elif isinstance(row, list) and len(row) >= 2:
            price, qty = row[0], row[1]
            cnt = row[2] if len(row) > 2 else 1
        else:
            raise VenueError(400, f"bad level {row!r}")
        out.append(Level(_decimal(price, "price"), _decimal(qty, "quantity"), int(cnt or 0)))
    return sort_levels(out, side)


@router.post("/feed")
async def push_feed(request: Request) -> Response:
    """Push a book and/or prints by hand: ``{"symbol": "BTC-USD", "bids": [[p, q, n]],
    "asks": [...], "trades": [{"id", "price", "quantity", "timestamp", "side"}], "region"}``."""
    cfg, market, engine = _parts(request)
    body: Any = await request.json()
    if not isinstance(body, dict):
        raise VenueError(400, "Body must be a JSON object")
    symbol = str(body.get("symbol") or "")
    pair = market.resolve_pair(symbol)
    if pair is None:
        raise VenueError(400, no_such_pair(symbol))
    now = cfg.now_ms()
    update = FeedUpdate()
    if "bids" in body or "asks" in body:
        ts = int(body.get("timestamp") or now)
        update.books[pair] = Snapshot(
            pair, _levels(body.get("bids"), "buy"), _levels(body.get("asks"), "sell"), ts,
            body.get("region"),
        )  # fmt: skip
    trades = body.get("trades") or []
    if not isinstance(trades, list):
        raise VenueError(400, "trades must be a list")
    prints: list[Print] = []
    for i, row in enumerate(trades):
        if not isinstance(row, dict):
            raise VenueError(400, f"bad trade {row!r}")
        prints.append(
            Print(
                id=str(row.get("id") or f"manual-{now}-{i}"),
                price=_decimal(row.get("price"), "price"),
                quantity=_decimal(row.get("quantity"), "quantity"),
                timestamp=int(row.get("timestamp") or now),
                side=str(row.get("side") or "buy").lower(),
            )
        )
    if prints:
        prints.sort(key=lambda p: p.timestamp)
        update.prints[pair] = prints
    result = await engine.push(update, now)
    return json_response({**result, "timestamp": now})
