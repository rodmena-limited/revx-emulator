"""Public market-data endpoints (no authentication), served from MarketState.

Symbols in paths/queries use the hyphen form (BTC-USD); responses use the slash form (BTC/USD).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from starlette.responses import Response

from revx_emulator.candles import build_candles, history_floor, resolve_window
from revx_emulator.config import REGIONS, EmulatorConfig
from revx_emulator.errors import VenueError, json_response, no_such_pair
from revx_emulator.state import DAY_MS, MarketState, decode_cursor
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
        # Measured: ``?symbols=ETH-BTC`` -> 400 ``No such pair: ETH-BTC`` (recorded tickers.json).
        wanted = [_pair(market, s.strip()) for s in symbols.split(",") if s.strip()]
    rows: list[dict[str, Any]] = []
    for pair in wanted:
        book = market.book(pair, region_name)
        if book is None:
            continue
        row = ticker_row(
            pair,
            market.pairs[pair]["quote_step"],
            book,
            market.trades.get(pair, []),
            region=region_name,
            now_ms=cfg.now_ms(),
        )
        if row is not None:
            rows.append(row)
    # Recorded (tickers_uk.json / tickers_eea.json): ``metadata`` is ``{timestamp}`` only; the
    # region is echoed per ROW.
    return json_response({"data": rows, "metadata": {"timestamp": cfg.now_ms()}})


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
        try:
            cursor_key = decode_cursor(cursor)
        except ValueError as exc:
            raise VenueError(400, "Invalid cursor") from exc
    # Measured quirk: a cursor walk that names no start_date ends after ~24 h of tape.
    floor = cfg.now_ms() - DAY_MS if cursor_key is not None and start_date is None else None
    page, next_cursor = market.trades_page(
        pair,
        start_ms=start_date,
        end_ms=end_date,
        cursor=cursor_key,
        limit=page_size,
        floor_ms=floor,
    )
    # Assumed: the venue's public partial page is unrecorded; every recorded last page on the
    # venue (auth trades, orders, private trades) uses the ``""`` sentinel, so we do too.
    metadata: dict[str, Any] = {"timestamp": cfg.now_ms(), "next_cursor": next_cursor or ""}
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
    floor = history_floor(window.interval_ms // 60_000, cfg.now_ms())
    rows = build_candles(market.trades.get(pair, []), window, floor_ms=floor)
    return json_response(
        {"data": rows, "metadata": {"region": region_name, "timestamp": cfg.now_ms()}}
    )


@router.get("/1.0/public/configuration/pairs")
async def configuration_pairs(request: Request) -> Response:
    return Response(content=_market(request).pairs_raw, media_type="application/json")


@router.get("/1.0/public/configuration/currencies")
async def configuration_currencies(request: Request) -> Response:
    return Response(content=_market(request).currencies_raw, media_type="application/json")
