"""``/_admin/faults``: switch faults on and off. No authentication (operator plane)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from starlette.responses import Response

from revx_emulator.errors import VenueError, json_response
from revx_emulator.faults import FAULT_NAMES, FaultError, FaultState

router = APIRouter(prefix="/_admin/faults")


def _faults(request: Request) -> FaultState:
    faults: FaultState = request.app.state.faults
    return faults


@router.get("")
async def list_faults(request: Request) -> Response:
    return json_response({"known": list(FAULT_NAMES), **_faults(request).to_wire()})


@router.post("")
async def set_faults(request: Request) -> Response:
    """Body: ``{"<fault>": {...config...} | true | false | null, ...}`` or
    ``{"name": "<fault>", "config": {...}}``."""
    faults = _faults(request)
    body: Any = await request.json()
    if not isinstance(body, dict):
        raise VenueError(400, "Body must be a JSON object")
    items: dict[str, Any] = body
    if "name" in body and isinstance(body["name"], str):
        items = {body["name"]: body.get("config", True)}
    try:
        for name, config in items.items():
            faults.set(name, config)
    except FaultError as exc:
        raise VenueError(400, str(exc)) from exc
    return json_response(faults.to_wire())


@router.delete("")
async def clear_all(request: Request) -> Response:
    faults = _faults(request)
    faults.clear()
    return json_response(faults.to_wire())


@router.delete("/{name}")
async def clear_one(request: Request, name: str) -> Response:
    faults = _faults(request)
    if name not in FAULT_NAMES:
        raise VenueError(404, f"unknown fault {name}")
    faults.clear(name)
    return json_response(faults.to_wire())
