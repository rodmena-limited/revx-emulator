"""Authenticated surface (`/api/1.0/*`). Signature verification happens in the middleware.

Implemented: balances, configuration (same bytes as public). Everything touching orders,
private trades and authenticated market data is PENDING the matching-engine ticket and
answers 501 with a venue-shaped body plus ``"pending": "matching-engine"``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Request
from starlette.responses import Response

from revx_emulator import __version__
from revx_emulator.config import EmulatorConfig
from revx_emulator.errors import VenueError, json_response
from revx_emulator.state import MarketState

router = APIRouter(prefix="/api/1.0")


@router.get("/balances")
async def balances(request: Request) -> Response:
    cfg: EmulatorConfig = request.app.state.config
    return json_response([b.to_wire() for b in cfg.balances])


@router.get("/configuration/pairs")
async def configuration_pairs(request: Request) -> Response:
    market: MarketState = request.app.state.market
    return Response(content=market.pairs_raw, media_type="application/json")


@router.get("/configuration/currencies")
async def configuration_currencies(request: Request) -> Response:
    market: MarketState = request.app.state.market
    return Response(content=market.currencies_raw, media_type="application/json")


# (method, path, description) — order matters: literal paths before parameterised ones.
PENDING: tuple[tuple[str, str, str], ...] = (
    ("POST", "/orders", "place order"),
    ("DELETE", "/orders", "cancel all orders"),
    ("GET", "/orders/active", "list active orders"),
    ("GET", "/orders/historical", "list historical orders"),
    ("GET", "/orders/fills/{venue_order_id}", "order fills"),
    ("GET", "/orders/{venue_order_id}", "get order"),
    ("PUT", "/orders/{venue_order_id}", "replace order"),
    ("DELETE", "/orders/{venue_order_id}", "cancel order"),
    ("GET", "/trades/private/{symbol}", "private trades"),
    ("GET", "/trades/all/{symbol}", "authenticated public trades"),
    ("GET", "/order-book/{symbol}", "authenticated order book"),
    ("GET", "/tickers", "authenticated tickers"),
    ("GET", "/candles/{symbol}", "authenticated candles"),
    ("GET", "/transactions", "transactions"),
)


def _pending(what: str) -> Callable[[Request], Awaitable[Response]]:
    async def endpoint(request: Request) -> Response:
        raise VenueError(
            501,
            f"Not implemented in revx-emulator {__version__}: {what}. "
            "Pending the matching-engine ticket (crypto-trader 0010, revx-emulator v0.1).",
            {"pending": "matching-engine"},
        )

    return endpoint


for _method, _path, _what in PENDING:
    router.add_api_route(
        _path,
        _pending(_what),
        methods=[_method],
        name=f"pending_{_method.lower()}_{_what.replace(' ', '_')}",
    )
