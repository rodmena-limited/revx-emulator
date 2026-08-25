"""Application factory."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import ORJSONResponse
from starlette.responses import Response

from revx_emulator import __version__
from revx_emulator.auth import RequestVerifier, SignatureMiddleware
from revx_emulator.config import EmulatorConfig
from revx_emulator.errors import VenueError, error_response
from revx_emulator.routes import admin, health, private, public
from revx_emulator.state import MarketState


async def _venue_error(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, VenueError)
    cfg: EmulatorConfig = request.app.state.config
    return error_response(exc.message, exc.status, cfg.now_ms(), exc.extra)


async def _validation_error(request: Request, exc: Exception) -> Response:
    """The venue answers malformed parameters with 400 + its error shape, not FastAPI's 422."""
    assert isinstance(exc, RequestValidationError)
    cfg: EmulatorConfig = request.app.state.config
    first = exc.errors()[0] if exc.errors() else {}
    loc = ".".join(str(p) for p in first.get("loc", ()))
    return error_response(f"Invalid request parameter: {loc}", 400, cfg.now_ms())


def create_app(config: EmulatorConfig | None = None) -> FastAPI:
    cfg = config or EmulatorConfig()
    market = MarketState(cfg.fixtures_dir)
    market.load(cfg.now_ms())

    app = FastAPI(
        title="revx-emulator",
        version=__version__,
        default_response_class=ORJSONResponse,
        description="Local test double for the Revolut X REST API. Never talks to the real venue.",
    )
    app.state.config = cfg
    app.state.market = market
    app.state.started_ms = cfg.now_ms()

    app.add_exception_handler(VenueError, _venue_error)
    app.add_exception_handler(RequestValidationError, _validation_error)

    app.include_router(health.router)
    app.include_router(public.router)
    app.include_router(private.router)
    app.include_router(admin.router)

    app.add_middleware(SignatureMiddleware, verifier=RequestVerifier(cfg), config=cfg)
    return app
