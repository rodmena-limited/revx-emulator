"""Authenticated account and order surface (``/api/1.0/*``). Signature verification happens
in the middleware, rate limiting in ``RateLimitMiddleware``, the feed is advanced before the
handler runs (``AdvanceMiddleware``), so every handler sees the current book.

Recorded shapes: ``orders/active`` / ``orders/historical`` answer
``{"data": [...], "metadata": {"next_cursor": "", "timestamp": ...}}`` and ``trades/private``
``{"data": [...], "metadata": {"timestamp": ..., "next_cursor": ""}}`` (key order differs, as
recorded). Ack shape ``{"data": [{"venue_order_id", "client_order_id", "state"}]}`` (docs) on
POST, PUT, DELETE one and DELETE all alike (the cancel shapes are assumed, unrecorded).
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Request
from starlette.responses import Response

from revx_emulator import __version__
from revx_emulator.config import EmulatorConfig
from revx_emulator.errors import VenueError, json_response, no_such_pair
from revx_emulator.faults import FaultState
from revx_emulator.matching.engine import MatchingEngine
from revx_emulator.matching.execution import OrderError
from revx_emulator.matching.orders import Fill
from revx_emulator.state import MarketState, decode_cursor
from revx_emulator.wire import fill_row

router = APIRouter(prefix="/api/1.0")
DEFAULT_PAGE = 100


def _engine(request: Request) -> tuple[MatchingEngine, EmulatorConfig]:
    engine: MatchingEngine = request.app.state.engine
    cfg: EmulatorConfig = request.app.state.config
    return engine, cfg


async def _body(request: Request) -> Any:
    raw = await request.body()
    if not raw:
        raise VenueError(400, "Missing request body")
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise VenueError(400, "Malformed JSON body") from exc


def _pairs(request: Request, symbols: str | None) -> list[str] | None:
    if not symbols:
        return None
    market: MarketState = request.app.state.market
    out: list[str] = []
    for raw in symbols.split(","):
        pair = market.resolve_pair(raw.strip())
        if pair is None:
            raise VenueError(400, no_such_pair(raw.strip()))
        out.append(pair)
    return out


def _list(value: str | None) -> list[str] | None:
    return [v.strip() for v in value.split(",") if v.strip()] if value else None


def _cursor(value: str | None) -> tuple[int, str] | None:
    if not value:
        return None
    try:
        return decode_cursor(value)
    except ValueError as exc:
        raise VenueError(400, "Invalid cursor") from exc


def _fill_rows(request: Request, fills: list[Fill]) -> list[dict[str, Any]]:
    faults: FaultState = request.app.state.faults
    rows = [
        fill_row(
            pair=f.pair,
            trade_id=f.trade_id,
            order_id=f.order_id,
            price=f.price,
            quantity=f.quantity,
            side=f.side,
            is_maker=f.is_maker,
            ts=f.ts,
        )
        for f in fills
    ]
    if faults.consume("out_of_order_fills") is not None:
        rows.reverse()
    if faults.consume("duplicate_fills") is not None:
        rows = [row for row in rows for _ in (0, 1)]
    return rows


def _run(engine_call: Any) -> Any:
    try:
        return engine_call()
    except OrderError as exc:
        raise VenueError(exc.status, exc.message) from exc


@router.get("/balances")
async def balances(request: Request) -> Response:
    engine, _ = _engine(request)
    return json_response(engine.ledger.to_wire())


@router.get("/configuration/pairs")
async def configuration_pairs(request: Request) -> Response:
    market: MarketState = request.app.state.market
    return Response(content=market.pairs_raw, media_type="application/json")


@router.get("/configuration/currencies")
async def configuration_currencies(request: Request) -> Response:
    market: MarketState = request.app.state.market
    return Response(content=market.currencies_raw, media_type="application/json")


# -- orders ----------------------------------------------------------------------------------


@router.post("/orders")
async def place_order(request: Request) -> Response:
    engine, cfg = _engine(request)
    body = await _body(request)
    order = _run(lambda: engine.place(body, cfg.now_ms()))
    return json_response({"data": [order.ack()], "metadata": {"timestamp": cfg.now_ms()}})


@router.delete("/orders")
async def cancel_all(request: Request, symbols: str | None = None) -> Response:
    engine, cfg = _engine(request)
    pairs = _pairs(request, symbols)
    targets: list[str | None] = [*pairs] if pairs else [None]
    cancelled = [o.ack() for p in targets for o in engine.cancel_all(cfg.now_ms(), pair=p)]
    return json_response({"data": cancelled, "metadata": {"timestamp": cfg.now_ms()}})


@router.get("/orders/active")
async def orders_active(
    request: Request,
    symbols: str | None = None,
    states: str | None = None,
    types: str | None = None,
    side: str | None = None,
) -> Response:
    engine, cfg = _engine(request)
    rows = engine.active(
        pairs=_pairs(request, symbols), states=_list(states), types=_list(types), side=side
    )
    return json_response(
        {
            "data": [o.to_wire() for o in rows],
            "metadata": {"next_cursor": "", "timestamp": cfg.now_ms()},
        }
    )


@router.get("/orders/historical")
async def orders_historical(
    request: Request,
    order_states: str | None = None,
    symbols: str | None = None,
    start_date: int | None = None,
    end_date: int | None = None,
    cursor: str | None = None,
    limit: int | None = None,
) -> Response:
    engine, cfg = _engine(request)
    page_size = DEFAULT_PAGE if limit is None else limit
    if page_size <= 0:
        raise VenueError(400, "Invalid limit")
    rows, next_cursor = engine.historical(
        states=_list(order_states),
        pairs=_pairs(request, symbols),
        start_ms=start_date,
        end_ms=end_date,
        cursor=_cursor(cursor),
        limit=page_size,
    )
    return json_response(
        {
            "data": [o.to_wire() for o in rows],
            "metadata": {"next_cursor": next_cursor, "timestamp": cfg.now_ms()},
        }
    )


@router.get("/orders/fills/{venue_order_id}")
async def order_fills(request: Request, venue_order_id: str) -> Response:
    engine, cfg = _engine(request)
    fills = _run(lambda: engine.fills_for(venue_order_id))
    return json_response(
        {"data": _fill_rows(request, fills), "metadata": {"timestamp": cfg.now_ms()}}
    )


@router.get("/orders/{venue_order_id}")
async def get_order(request: Request, venue_order_id: str) -> Response:
    engine, cfg = _engine(request)
    order = _run(lambda: engine.get(venue_order_id))
    return json_response({"data": order.to_wire(), "metadata": {"timestamp": cfg.now_ms()}})


@router.put("/orders/{venue_order_id}")
async def replace_order(request: Request, venue_order_id: str) -> Response:
    engine, cfg = _engine(request)
    body = await _body(request)
    child = _run(lambda: engine.replace(venue_order_id, body, cfg.now_ms()))
    return json_response({"data": [child.ack()], "metadata": {"timestamp": cfg.now_ms()}})


@router.delete("/orders/{venue_order_id}")
async def cancel_order(request: Request, venue_order_id: str) -> Response:
    engine, cfg = _engine(request)
    order = _run(lambda: engine.cancel(venue_order_id, cfg.now_ms()))
    # Assumed (no recording of a cancel yet): the same ack envelope as POST/PUT/cancel-all.
    return json_response({"data": [order.ack()], "metadata": {"timestamp": cfg.now_ms()}})


@router.get("/trades/private/{symbol}")
async def private_trades(
    request: Request,
    symbol: str,
    start_date: int | None = None,
    end_date: int | None = None,
    cursor: str | None = None,
    limit: int | None = None,
) -> Response:
    engine, cfg = _engine(request)
    market: MarketState = request.app.state.market
    pair = market.resolve_pair(symbol)
    if pair is None:
        raise VenueError(400, no_such_pair(symbol))
    page_size = DEFAULT_PAGE if limit is None else limit
    if page_size <= 0:
        raise VenueError(400, "Invalid limit")
    fills, next_cursor = engine.private_trades(
        pair, start_ms=start_date, end_ms=end_date, cursor=_cursor(cursor), limit=page_size
    )
    return json_response(
        {
            "data": _fill_rows(request, fills),
            "metadata": {"timestamp": cfg.now_ms(), "next_cursor": next_cursor},
        }
    )


@router.get("/transactions")
async def transactions(request: Request) -> Response:
    raise VenueError(
        501,
        f"Not implemented in revx-emulator {__version__}: transactions (no recording yet).",
        {"pending": "transactions"},
    )
