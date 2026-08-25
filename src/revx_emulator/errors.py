"""Venue-shaped error bodies and the exception the routes raise.

Every error the real venue was observed to return has the shape
``{"message": str, "error_id": uuid, "timestamp": epoch_ms}`` with the keys in
that order (see ``fixtures/errors/*.json``). Everything here reproduces that.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

import orjson
from starlette.responses import Response

# Messages measured on the venue (byte-exact) -------------------------------
MSG_CANDLE_WINDOW_LIMIT = "Lookup window interval exceeds the limit of 1000 candles"
MSG_TIMESTAMP_FUTURE = "Request timestamp is in the future"
MSG_RATE_LIMIT = "Rate limit exceeded"  # recorded: ``Rate limit exceeded | status=429 | ...``
# Messages assumed (not yet measured) -------------------------------------
MSG_UNAUTHORIZED = "Unauthorized"
MSG_TIMESTAMP_STALE = "Request timestamp is too old"  # measured: -45 s -> 409 (text unmeasured)
MSG_INSUFFICIENT_FUNDS = "Insufficient funds"
MSG_ORDER_NOT_FOUND = "Order not found"
MSG_DUPLICATE_CLIENT_ID = "Duplicate client_order_id"
MSG_POST_ONLY_CROSS = "Post-only order would cross the book"
MSG_ORDER_NOT_OPEN = "Order is not open"


def no_such_pair(symbol: str) -> str:
    """Measured: ``GET .../tickers?symbols=ETH-BTC`` -> 400 ``No such pair: ETH-BTC``."""
    return f"No such pair: {symbol}"


class VenueError(Exception):
    """Raised by route handlers; turned into a venue-shaped JSON error by the app."""

    def __init__(self, status: int, message: str, extra: Mapping[str, Any] | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra: dict[str, Any] = dict(extra or {})


def error_body(message: str, now_ms: int, extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"message": message, "error_id": str(uuid.uuid4()), "timestamp": now_ms}
    if extra:
        body.update(extra)
    return body


def json_response(payload: Any, status: int = 200) -> Response:
    """Compact JSON exactly as the venue sends it (no spaces, insertion-ordered keys)."""
    return Response(
        content=orjson.dumps(payload), status_code=status, media_type="application/json"
    )


def error_response(
    message: str, status: int, now_ms: int, extra: Mapping[str, Any] | None = None
) -> Response:
    return json_response(error_body(message, now_ms, extra), status)


def rate_limit_response(now_ms: int, retry_after_ms: int) -> Response:
    """429 with the recorded body and ``Retry-After`` in MILLISECONDS (venue quirk)."""
    resp = error_response(MSG_RATE_LIMIT, 429, now_ms)
    resp.headers["retry-after"] = str(max(0, retry_after_ms))
    return resp
