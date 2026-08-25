"""Liveness/readiness probes. HEAD is served with the same status and headers as GET, empty body."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import orjson
from fastapi import APIRouter, Request
from starlette.responses import Response

from revx_emulator.state import MarketState

router = APIRouter()

Probe = Callable[[Request], tuple[int, dict[str, Any]]]


def _healthz(_: Request) -> tuple[int, dict[str, Any]]:
    return 200, {"status": "ok"}


def _readyz(request: Request) -> tuple[int, dict[str, Any]]:
    market: MarketState = request.app.state.market
    if market.loaded:
        return 200, {"status": "ok", "fixtures": "loaded", "symbols": market.symbols()}
    return 503, {"status": "degraded", "fixtures": "not_loaded", "load_error": market.load_error}


def probe_response(request: Request, probe: Probe) -> Response:
    status, payload = probe(request)
    body = orjson.dumps(payload)
    headers = {"cache-control": "no-store"}
    if request.method == "HEAD":
        resp = Response(
            content=b"", status_code=status, media_type="application/json", headers=headers
        )
        # RFC 9110: HEAD advertises the length a GET would return, but sends no body.
        resp.headers["content-length"] = str(len(body))
        return resp
    return Response(
        content=body, status_code=status, media_type="application/json", headers=headers
    )


async def healthz(request: Request) -> Response:
    return probe_response(request, _healthz)


async def readyz(request: Request) -> Response:
    return probe_response(request, _readyz)


router.add_api_route("/healthz", healthz, methods=["GET", "HEAD"], name="healthz")
router.add_api_route("/readyz", readyz, methods=["GET", "HEAD"], name="readyz")
