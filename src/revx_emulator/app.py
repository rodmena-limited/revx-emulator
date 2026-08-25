"""Application factory: feed -> market state -> matching engine, wrapped in the middleware
stack (outer to inner): metrics, faults, signature verification, rate limits, feed advance.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
from collections.abc import AsyncIterator

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import ORJSONResponse
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from revx_emulator import __version__
from revx_emulator.auth import RequestVerifier, SignatureMiddleware
from revx_emulator.clock import VenueClock
from revx_emulator.config import EmulatorConfig
from revx_emulator.errors import VenueError, error_response
from revx_emulator.faults import FAULT_NAMES, FaultMiddleware, FaultState
from revx_emulator.feeds import build_feed
from revx_emulator.feeds.base import Feed, Level
from revx_emulator.fills.runner import FillRunner
from revx_emulator.limits import RateLimiter, RateLimitMiddleware
from revx_emulator.matching.engine import MatchingEngine
from revx_emulator.matching.ledger import Ledger
from revx_emulator.matching.orders import IdMinter
from revx_emulator.metrics import Metrics, MetricsMiddleware
from revx_emulator.metrics import router as metrics_router
from revx_emulator.routes import admin, faults, health, private, private_md, public
from revx_emulator.state import MarketState

log = logging.getLogger("revx_emulator.app")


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


class AdvanceMiddleware:
    """Pump the feed before every ``/api/**`` request so handlers see the current market."""

    def __init__(self, app: ASGIApp, engine: MatchingEngine, clock: VenueClock) -> None:
        self._app = app
        self._engine = engine
        self._clock = clock

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].startswith("/api/"):
            await self._engine.advance(self._clock())
        await self._app(scope, receive, send)


def _start_levels(market: MarketState) -> dict[str, tuple[Level, Level]]:
    out: dict[str, tuple[Level, Level]] = {}
    for pair, snap in market.snapshots.items():
        if snap.bids and snap.asks:
            out[pair] = (snap.bids[0], snap.asks[0])
    return out


def create_app(config: EmulatorConfig | None = None, *, feed: Feed | None = None) -> FastAPI:
    """``feed`` overrides the one ``config.feed`` would build (tests inject a fake Redis)."""
    base = config or EmulatorConfig()
    clock = VenueClock(base.now_ms)
    cfg = dataclasses.replace(base, now_ms=clock)
    market = MarketState(
        cfg.fixtures_dir, account_region=cfg.account_region, tape_cap=cfg.engine.tape_cap
    )
    market.load(cfg.now_ms())
    metrics = Metrics()
    faults_state = FaultState(clock)
    feed = feed if feed is not None else build_feed(cfg.feed, _start_levels(market))
    runner = FillRunner(
        cfg.engine.fill_model,
        seed=cfg.engine.seed,
        intensity_a=cfg.engine.intensity_a,
        intensity_k=cfg.engine.intensity_k,
        on_fill=lambda model: metrics.fills.labels(model).inc(),
    )
    engine = MatchingEngine(
        market=market,
        ledger=Ledger(cfg.balances),
        feed=feed,
        runner=runner,
        ids=IdMinter(cfg.engine.seed),
        config=cfg.engine,
        faults=faults_state,
        now_ms=clock,
        on_feed=lambda kind: metrics.feed_updates.labels(kind).inc(),
    )
    limiter = RateLimiter(cfg.limits)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await feed.start(clock())
        await engine.advance(clock())
        task: asyncio.Task[None] | None = None
        if cfg.feed.pump_interval_ms > 0:
            task = asyncio.create_task(_pump_loop(engine, clock, cfg.feed.pump_interval_ms))
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await feed.close()

    app = FastAPI(
        title="revx-emulator",
        version=__version__,
        default_response_class=ORJSONResponse,
        description="Local test double for the Revolut X REST API. Never talks to the real venue.",
        lifespan=lifespan,
    )
    app.state.config = cfg
    app.state.clock = clock
    app.state.market = market
    app.state.engine = engine
    app.state.feed = feed
    app.state.faults = faults_state
    app.state.limiter = limiter
    app.state.metrics = metrics
    app.state.started_ms = cfg.now_ms()

    def refresh_metrics() -> None:
        for bucket in limiter.all_buckets():
            state = bucket.state(clock())
            value = state["tokens"] if "tokens" in state else state["limit"] - state["used"]
            metrics.bucket_tokens.labels(bucket.name).set(float(value))
        for name in FAULT_NAMES:
            metrics.faults_active.labels(name).set(1.0 if faults_state.get(name) else 0.0)
        metrics.orders_open.set(sum(1 for o in engine.orders.values() if o.is_open))

    app.state.refresh_metrics = refresh_metrics

    app.add_exception_handler(VenueError, _venue_error)
    app.add_exception_handler(RequestValidationError, _validation_error)

    app.include_router(health.router)
    app.include_router(metrics_router)
    app.include_router(public.router)
    app.include_router(private_md.router)
    app.include_router(private.router)
    app.include_router(admin.router)
    app.include_router(faults.router)

    # add_middleware wraps outermost-last: listed here inner -> outer.
    app.add_middleware(AdvanceMiddleware, engine=engine, clock=clock)
    app.add_middleware(
        RateLimitMiddleware,
        limiter=limiter,
        now_ms=clock,
        on_refused=lambda bucket: metrics.rate_limited.labels(bucket).inc(),
    )
    app.add_middleware(SignatureMiddleware, verifier=RequestVerifier(cfg, faults_state), config=cfg)
    app.add_middleware(FaultMiddleware, faults=faults_state, now_ms=clock)
    app.add_middleware(MetricsMiddleware, metrics=metrics)
    return app


async def _pump_loop(engine: MatchingEngine, clock: VenueClock, interval_ms: int) -> None:
    while True:
        await asyncio.sleep(interval_ms / 1000.0)
        try:
            await engine.advance(clock())
        except Exception:  # keep the loop alive; the feed reports its own errors
            log.exception("feed pump failed")
