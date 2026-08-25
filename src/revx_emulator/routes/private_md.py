"""Authenticated market data (``/api/1.0/{order-book,trades/all,tickers,candles}``).

Recorded 2026-08-25: the book and trades answer in the ABBREVIATED shape (``wire.py``), tickers
and candles in the long shape; ``metadata`` carries ``timestamp`` (and ``next_cursor`` on
trades) and never a ``region``. The account's region is bound server-side (measured: the UK
account's ``/1.0`` book == public ``region=UK``): the book and tickers are served from the
ACCOUNT ladder - the very snapshot the matching engine executes against - so authenticated
market data can never disagree with the fills.

The public ``~24 h cursor-only walk`` quirk was measured on the PUBLIC trades endpoint only and
is not applied here (unmeasured on ``/1.0/trades/all``).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from starlette.responses import Response

from revx_emulator.candles import build_candles, history_floor, resolve_window
from revx_emulator.config import EmulatorConfig
from revx_emulator.errors import VenueError, json_response, no_such_pair
from revx_emulator.state import MarketState, decode_cursor
from revx_emulator.tickers import ticker_row
from revx_emulator.wire import auth_level, auth_trade

router = APIRouter(prefix="/api/1.0")
DEFAULT_TRADES_LIMIT = 200


def _market(request: Request) -> tuple[MarketState, EmulatorConfig]:
    market: MarketState = request.app.state.market
    cfg: EmulatorConfig = request.app.state.config
    if not market.loaded:
        raise VenueError(503, "Emulator market state not loaded", {"load_error": market.load_error})
    return market, cfg


def _pair(market: MarketState, symbol: str) -> str:
    pair = market.resolve_pair(symbol)
    if pair is None:
        raise VenueError(400, no_such_pair(symbol))
    return pair


@router.get("/order-book/{symbol}")
async def order_book(request: Request, symbol: str, limit: int | None = None) -> Response:
    market, cfg = _market(request)
    pair = _pair(market, symbol)
    if limit is not None and limit <= 0:
        raise VenueError(400, "Invalid limit")
    ts = cfg.now_ms()
    book = market.account_book(pair, limit)
    names = market.currency_names
    asks = [auth_level(pair, "sell", lv, ts, names) for lv in book.asks] if book else []
    bids = [auth_level(pair, "buy", lv, ts, names) for lv in book.bids] if book else []
    return json_response({"data": {"asks": asks, "bids": bids}, "metadata": {"timestamp": ts}})


@router.get("/trades/all/{symbol}")
async def trades_all(
    request: Request,
    symbol: str,
    start_date: int | None = None,
    end_date: int | None = None,
    cursor: str | None = None,
    limit: int | None = None,
) -> Response:
    market, cfg = _market(request)
    pair = _pair(market, symbol)
    page_size = DEFAULT_TRADES_LIMIT if limit is None else limit
    if page_size <= 0:
        raise VenueError(400, "Invalid limit")
    cursor_key = None
    if cursor:
        try:
            cursor_key = decode_cursor(cursor)
        except ValueError as exc:
            raise VenueError(400, "Invalid cursor") from exc
    page, next_cursor = market.trades_page(
        pair, start_ms=start_date, end_ms=end_date, cursor=cursor_key, limit=page_size
    )
    rows = [auth_trade(pair, t, market.currency_names) for t in page]
    return json_response(
        {"data": rows, "metadata": {"timestamp": cfg.now_ms(), "next_cursor": next_cursor or ""}}
    )


@router.get("/tickers")
async def tickers(request: Request, symbols: str | None = None) -> Response:
    market, cfg = _market(request)
    wanted = market.symbols()
    if symbols:
        # Measured: an unknown symbol is 400 ``No such pair: X`` (not silently dropped).
        wanted = [_pair(market, s.strip()) for s in symbols.split(",") if s.strip()]
    rows: list[dict[str, Any]] = []
    for pair in wanted:
        book = market.account_book(pair)
        if book is None:
            continue
        row = ticker_row(
            pair,
            market.pairs[pair]["quote_step"],
            book,
            market.trades.get(pair, []),
            now_ms=cfg.now_ms(),
        )
        if row is not None:
            rows.append(row)
    return json_response({"data": rows, "metadata": {"timestamp": cfg.now_ms()}})


@router.get("/candles/{symbol}")
async def candles(
    request: Request,
    symbol: str,
    interval: int | None = None,
    since: int | None = None,
    until: int | None = None,
) -> Response:
    market, cfg = _market(request)
    pair = _pair(market, symbol)
    window = resolve_window(interval, since, until, cfg.now_ms())
    floor = history_floor(window.interval_ms // 60_000, cfg.now_ms())
    rows = build_candles(market.trades.get(pair, []), window, floor_ms=floor)
    return json_response({"data": rows, "metadata": {"timestamp": cfg.now_ms()}})
