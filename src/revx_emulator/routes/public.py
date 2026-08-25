"""Public market-data endpoints (no authentication), served from MarketState.

Symbols in paths/queries use the hyphen form (BTC-USD); responses use the slash form (BTC/USD).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from starlette.responses import Response

from revx_emulator.candles import build_candles, resolve_window
from revx_emulator.config import REGIONS, EmulatorConfig
from revx_emulator.errors import VenueError, json_response, no_such_pair
from revx_emulator.state import MarketState
from revx_emulator.tickers import ticker_row

router = APIRouter(prefix="/api")

DEFAULT_TRADES_LIMIT = 200  # assumption: the recorded sample returned 200 rows


def _market(request: Request) -> MarketState:
    market: MarketState = request.app.state.market
    if not market.loaded:
        raise VenueError(503, "Emulator market state not loaded", {"load_error": market.load_error})
    return market


def _config(request: Request) -> EmulatorConfig:
    cfg: EmulatorConfig = request.app.state.config
    return cfg


def _region(value: str | None, config: EmulatorConfig) -> str:
    if value is None:
        return config.default_region
    if value not in REGIONS:
        raise VenueError(400, f"Invalid region: {value}")
    return value


def _pair(market: MarketState, symbol: str) -> str:
    pair = market.resolve_pair(symbol)
    if pair is None:
        raise VenueError(400, no_such_pair(symbol))
    return pair


@router.get("/2.0/public/order-book/{symbol}")
async def order_book(
    request: Request, symbol: str, limit: int | None = None, region: str | None = None
) -> Response:
    market, cfg = _market(request), _config(request)
    pair = _pair(market, symbol)
    region_name = _region(region, cfg)
    if limit is not None and limit <= 0:
        raise VenueError(400, "Invalid limit")
    book = market.book(pair, region_name, limit)
    asks, bids = (book.asks, book.bids) if book is not None else ([], [])
    return json_response(
        {
            "data": {"asks": asks, "bids": bids},
            "metadata": {"region": region_name, "timestamp": cfg.now_ms()},
        }
    )


@router.get("/1.0/public/tickers")
async def tickers(
    request: Request, symbols: str | None = None, region: str | None = None
) -> Response:
    market, cfg = _market(request), _config(request)
    region_name = _region(region, cfg)
    wanted = market.symbols()
    if symbols:
        requested = [market.resolve_pair(s.strip()) for s in symbols.split(",") if s.strip()]
        wanted = [p for p in requested if p is not None and p in wanted]
    rows: list[dict[str, Any]] = []
    for pair in wanted:
        book = market.book(pair, region_name)
        if book is None:
            continue
        row = ticker_row(pair, market.pairs[pair]["quote_step"], book, market.trades.get(pair, []))
        if row is not None:
            rows.append(row)
    return json_response(
        {"data": rows, "metadata": {"region": region_name, "timestamp": cfg.now_ms()}}
    )


@router.get("/1.0/public/trades/all")
async def trades_all(
    request: Request,
    symbol: str | None = None,
    start_date: int | None = None,
    end_date: int | None = None,
    cursor: str | None = None,
    limit: int | None = None,
) -> Response:
    market, cfg = _market(request), _config(request)
    if symbol is None:
        raise VenueError(400, "Missing required parameter: symbol")
    pair = _pair(market, symbol)
    page_size = DEFAULT_TRADES_LIMIT if limit is None else limit
    if page_size <= 0:
        raise VenueError(400, "Invalid limit")
    cursor_key = None
    if cursor is not None:
        from revx_emulator.state import decode_cursor

        try:
            cursor_key = decode_cursor(cursor)
        except ValueError as exc:
            raise VenueError(400, "Invalid cursor") from exc
    page, next_cursor = market.trades_page(
        pair, start_ms=start_date, end_ms=end_date, cursor=cursor_key, limit=page_size
    )
    metadata: dict[str, Any] = {"timestamp": cfg.now_ms()}
    if next_cursor is not None:
        metadata["next_cursor"] = next_cursor
    return json_response({"data": page, "metadata": metadata})


@router.get("/1.0/public/candles/{symbol}")
async def candles(
    request: Request,
    symbol: str,
    interval: int | None = None,
    since: int | None = None,
    until: int | None = None,
    region: str | None = None,
) -> Response:
    market, cfg = _market(request), _config(request)
    pair = _pair(market, symbol)
    region_name = _region(region, cfg)
    window = resolve_window(interval, since, until, cfg.now_ms())
    rows = build_candles(market.trades.get(pair, []), window)
    return json_response(
        {"data": rows, "metadata": {"region": region_name, "timestamp": cfg.now_ms()}}
    )


@router.get("/1.0/public/configuration/pairs")
async def configuration_pairs(request: Request) -> Response:
    return Response(content=_market(request).pairs_raw, media_type="application/json")


@router.get("/1.0/public/configuration/currencies")
async def configuration_currencies(request: Request) -> Response:
    return Response(content=_market(request).currencies_raw, media_type="application/json")
