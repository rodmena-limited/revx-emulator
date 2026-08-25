"""Operator plane: reset the market state from fixtures, inspect state (keys are redacted)."""

from __future__ import annotations

from fastapi import APIRouter, Request
from starlette.responses import Response

from revx_emulator import __version__
from revx_emulator.auth import redact
from revx_emulator.config import EmulatorConfig
from revx_emulator.errors import json_response
from revx_emulator.state import MarketState

router = APIRouter(prefix="/_admin")


@router.post("/reset")
async def reset(request: Request) -> Response:
    cfg: EmulatorConfig = request.app.state.config
    market: MarketState = request.app.state.market
    market.reset(cfg.now_ms())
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
    cfg: EmulatorConfig = request.app.state.config
    market: MarketState = request.app.state.market
    return json_response(
        {
            "emulator": {
                "version": __version__,
                "started_at": request.app.state.started_ms,
                "now": cfg.now_ms(),
            },
            "config": {
                "default_region": cfg.default_region,
                "future_tolerance_ms": cfg.future_tolerance_ms,
                "past_tolerance_ms": cfg.past_tolerance_ms,
                "api_keys": [redact(k) for k in cfg.api_keys],
                "balances": [b.to_wire() for b in cfg.balances],
            },
            "market": market.summary(),
        }
    )
