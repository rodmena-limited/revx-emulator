"""Switchable faults (``/_admin/faults``). Every fault has an on/off test with a negative control.

  storm_429            every ``/api/**`` request -> 429 + Retry-After (ms)
  post_5xx             ``POST /api/1.0/orders`` -> 5xx before the engine sees it
  timeout_after_accept order CREATED, then the response is dropped (``mode: drop``, the
                       connection closes after the status line) or held (``mode: delay``)
  malformed_body       2xx bodies on ``/api/**`` truncated or replaced with garbage
  duplicate_fills      every fill row returned twice (orders/fills, trades/private)
  out_of_order_fills   fill rows returned shuffled (deterministic reverse)
  clock_skew           venue clock offset (``offset_ms``) - moves signatures windows too
  revoked_key          401 for ONE api key id (``api_key``); other keys keep working
  venue_down           connection closed without a response for ``duration_ms`` / ``remaining``
                       requests (the listening socket stays up so ``/_admin`` still answers)
  post_only_race       the next ``remaining`` post-only orders are rejected as crossing
  replace_404          ``PUT /api/1.0/orders/<id>`` -> 404 "Active order with ID '<id>' not
                       found." for ``remaining`` requests - the parent-lookup race crypto-trader
                       measured live (433 on 2026-08-31) and hardened against (their #123)
``remaining`` (when accepted) counts hits down to zero and then clears the fault by itself.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from revx_emulator.clock import VenueClock
from revx_emulator.errors import error_body, json_response, rate_limit_response

FAULT_NAMES: tuple[str, ...] = (
    "storm_429",
    "post_5xx",
    "timeout_after_accept",
    "malformed_body",
    "duplicate_fills",
    "out_of_order_fills",
    "clock_skew",
    "revoked_key",
    "venue_down",
    "post_only_race",
    "replace_404",
)
ORDERS_PATH = "/api/1.0/orders"


class FaultError(ValueError):
    """Unknown fault name or invalid configuration."""


class ConnectionDropped(Exception):
    """Raised AFTER the status line was sent: uvicorn closes the TCP connection."""


def _int(cfg: Mapping[str, Any], key: str, default: int | None, *, minimum: int = 0) -> int | None:
    value = cfg.get(key, default)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise FaultError(f"{key} must be an integer >= {minimum}")
    return value


def _choice(cfg: Mapping[str, Any], key: str, allowed: tuple[str, ...], default: str) -> str:
    value = str(cfg.get(key, default))
    if value not in allowed:
        raise FaultError(f"{key} must be one of {allowed}")
    return value


class FaultState:
    def __init__(self, clock: VenueClock) -> None:
        self._clock = clock
        self.active: dict[str, dict[str, Any]] = {}
        self.hits: dict[str, int] = dict.fromkeys(FAULT_NAMES, 0)

    # -- configuration --------------------------------------------------------------------
    def set(self, name: str, config: Mapping[str, Any] | bool | None) -> dict[str, Any] | None:
        if name not in FAULT_NAMES:
            raise FaultError(f"unknown fault {name!r}; known: {', '.join(FAULT_NAMES)}")
        if config is None or config is False:
            self.clear(name)
            return None
        cfg: Mapping[str, Any] = {} if config is True else config
        if not isinstance(cfg, Mapping):
            raise FaultError(f"{name}: config must be an object or a boolean")
        normalised = self._normalise(name, cfg)
        self.active[name] = normalised
        if name == "clock_skew":
            self._clock.offset_ms = int(normalised["offset_ms"])
        return normalised

    def _normalise(self, name: str, cfg: Mapping[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if name in ("storm_429", "malformed_body"):
            out["paths"] = str(cfg.get("paths", "/api/"))
        if name == "storm_429":
            out["retry_after_ms"] = _int(cfg, "retry_after_ms", 1_000)
        if name == "post_5xx":
            status = _int(cfg, "status", 503, minimum=500)
            if status is None or status > 599:
                raise FaultError("status must be 5xx")
            out["status"] = status
        if name == "timeout_after_accept":
            out["mode"] = _choice(cfg, "mode", ("drop", "delay"), "drop")
            out["delay_ms"] = _int(cfg, "delay_ms", 10_000)
        if name == "malformed_body":
            out["mode"] = _choice(cfg, "mode", ("truncate", "garbage"), "truncate")
        if name == "clock_skew":
            offset = cfg.get("offset_ms")
            if isinstance(offset, bool) or not isinstance(offset, int):
                raise FaultError("clock_skew needs an integer offset_ms")
            out["offset_ms"] = offset
        if name == "revoked_key":
            keys = cfg.get("api_keys") or ([cfg["api_key"]] if cfg.get("api_key") else [])
            if not keys or not all(isinstance(k, str) and k for k in keys):
                raise FaultError("revoked_key needs api_key or api_keys")
            out["api_keys"] = [k[:6] + "…" for k in keys]  # never echoed in full
            out["_keys"] = list(keys)
        if name == "venue_down":
            duration = _int(cfg, "duration_ms", None)
            out["until_ms"] = None if duration is None else self._clock() + duration
        if name == "post_only_race":
            out["remaining"] = _int(cfg, "remaining", 1, minimum=1)
        elif name not in ("clock_skew", "revoked_key"):
            out["remaining"] = _int(cfg, "remaining", None, minimum=1)
        return out

    def clear(self, name: str | None = None) -> None:
        names = [name] if name is not None else list(self.active)
        for n in names:
            if n == "clock_skew":
                self._clock.offset_ms = 0
            self.active.pop(n, None)

    def get(self, name: str) -> dict[str, Any] | None:
        cfg = self.active.get(name)
        if cfg is None:
            return None
        until = cfg.get("until_ms")
        if until is not None and self._clock() >= until:
            self.clear(name)
            return None
        return cfg

    def consume(self, name: str) -> dict[str, Any] | None:
        """The fault's config when it fires now (counting the hit), else None."""
        cfg = self.get(name)
        if cfg is None:
            return None
        self.hits[name] += 1
        remaining = cfg.get("remaining")
        if remaining is not None:
            cfg["remaining"] = remaining - 1
            if cfg["remaining"] <= 0:
                self.clear(name)
        return cfg

    def is_revoked(self, api_key: str | None) -> bool:
        cfg = self.get("revoked_key")
        if cfg is None or api_key is None:
            return False
        if api_key in cfg["_keys"]:
            self.hits["revoked_key"] += 1
            return True
        return False

    def to_wire(self) -> dict[str, Any]:
        active = {
            name: {k: v for k, v in cfg.items() if not k.startswith("_")}
            for name, cfg in self.active.items()
        }
        return {"active": active, "hits": dict(self.hits), "clock_offset_ms": self._clock.offset_ms}


class _Capture:
    """Buffers one ASGI response so a fault can rewrite or withhold it."""

    def __init__(self, send: Send) -> None:
        self.send = send
        self.start: Message | None = None
        self.body = b""

    async def __call__(self, message: Message) -> None:
        if message["type"] == "http.response.start":
            self.start = message
        elif message["type"] == "http.response.body":
            self.body += message.get("body", b"")

    async def flush(self, body: bytes | None = None) -> None:
        assert self.start is not None
        payload = self.body if body is None else body
        headers = [(k, v) for k, v in self.start["headers"] if k.lower() != b"content-length"]
        headers.append((b"content-length", str(len(payload)).encode()))
        await self.send({**self.start, "headers": headers})
        await self.send({"type": "http.response.body", "body": payload, "more_body": False})

    async def drop(self) -> None:
        """Status line out, then the connection is closed (raise after response start)."""
        assert self.start is not None
        await self.send(self.start)
        raise ConnectionDropped(f"dropped after status {self.start['status']}")


class FaultMiddleware:
    def __init__(self, app: ASGIApp, faults: FaultState, now_ms: Callable[[], int]) -> None:
        self._app = app
        self._faults = faults
        self._now = now_ms

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        path, method = scope["path"], scope["method"]
        f = self._faults
        if not path.startswith("/_admin") and f.consume("venue_down") is not None:
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-length", b"2")],
                }
            )
            raise ConnectionDropped("venue_down")
        storm = f.get("storm_429")
        if storm is not None and path.startswith(storm["paths"]):
            f.consume("storm_429")
            await rate_limit_response(self._now(), storm["retry_after_ms"])(scope, receive, send)
            return
        if (
            method == "PUT"
            and path.startswith(ORDERS_PATH + "/")
            and f.consume("replace_404") is not None
        ):
            oid = path.rsplit("/", 1)[-1]
            payload = error_body(f"Active order with ID '{oid}' not found.", self._now())
            await json_response(payload, 404)(scope, receive, send)
            return
        is_place = method == "POST" and path == ORDERS_PATH
        if is_place and (cfg := f.consume("post_5xx")) is not None:
            payload = error_body("Service unavailable", self._now())
            await json_response(payload, cfg["status"])(scope, receive, send)
            return
        timeout = f.get("timeout_after_accept") if is_place else None  # consumed on 2xx only
        malformed = f.get("malformed_body")
        if malformed is not None and not path.startswith(malformed["paths"]):
            malformed = None
        if timeout is None and malformed is None:
            await self._app(scope, receive, send)
            return
        capture = _Capture(send)
        await self._app(scope, receive, capture)
        if capture.start is None:
            return
        if timeout is not None and 200 <= capture.start["status"] < 300:
            f.consume("timeout_after_accept")  # the order exists: now the fault has fired
            if timeout["mode"] == "drop":
                await capture.drop()
            await asyncio.sleep(timeout["delay_ms"] / 1000.0)
        if malformed is not None and 200 <= capture.start["status"] < 300:
            f.consume("malformed_body")
            body: bytes = capture.body[: max(1, len(capture.body) // 2)]
            if malformed["mode"] == "garbage":
                body = b"\x00\xff<not json>" + body[:8]
            await capture.flush(body)
            return
        await capture.flush()
