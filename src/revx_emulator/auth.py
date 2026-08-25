"""Ed25519 request verification for the authenticated surface.

Protected: ``/api/**`` minus ``/api/*/public/``.

Order of checks (assumed; the venue's order is unmeasured — see README "Assumptions"):
  1. API key header present and known           -> else 401
  2. timestamp header is an integer (epoch ms)  -> else 401
  3. signature header decodes as base64         -> else 401
  4. Ed25519 verify over the rebuilt message    -> else 401
  5. timestamp > now + future_tolerance         -> 409 "Request timestamp is in the future"
  6. timestamp < now - past_tolerance           -> 409 (measured: -45 s -> 409; text assumed)
A key listed by the ``revoked_key`` fault is treated as unknown (401) while the fault is on.
The signature is verified over the RAW bytes the client sent (path, query, body), which is
what a correct client must sign; no re-minification is attempted.

Logging never includes a full key or signature: only a 6/8-character prefix.
"""

from __future__ import annotations

import base64
import binascii
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import orjson
from cryptography.exceptions import InvalidSignature
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from revx_emulator.config import EmulatorConfig
from revx_emulator.errors import (
    MSG_TIMESTAMP_FUTURE,
    MSG_TIMESTAMP_STALE,
    MSG_UNAUTHORIZED,
    error_body,
)
from revx_emulator.faults import FaultState
from revx_emulator.signing import HEADER_API_KEY, HEADER_SIGNATURE, HEADER_TIMESTAMP, build_message

log = logging.getLogger("revx_emulator.auth")

PUBLIC_PREFIXES: tuple[str, ...] = ("/api/1.0/public/", "/api/2.0/public/")
PROTECTED_PREFIX = "/api/"


def redact(value: str | None, keep: int = 6) -> str:
    if not value:
        return "-"
    return value[:keep] + "…" if len(value) > keep else value


@dataclass(frozen=True)
class Rejection:
    status: int
    message: str
    reason: str  # internal, for logs/tests only


class RequestVerifier:
    def __init__(self, config: EmulatorConfig, faults: FaultState | None = None):
        self._config = config
        self._faults = faults

    @staticmethod
    def is_protected(path: str) -> bool:
        return path.startswith(PROTECTED_PREFIX) and not path.startswith(PUBLIC_PREFIXES)

    def verify(
        self,
        method: str,
        path: str,
        query: bytes,
        body: bytes,
        headers: Mapping[str, str],
    ) -> Rejection | None:
        api_key = headers.get(HEADER_API_KEY.lower())
        public_key = self._config.api_keys.get(api_key or "")
        if public_key is None:
            return Rejection(401, MSG_UNAUTHORIZED, "unknown_api_key")
        if self._faults is not None and self._faults.is_revoked(api_key):
            return Rejection(401, MSG_UNAUTHORIZED, "revoked_key")

        ts_raw = headers.get(HEADER_TIMESTAMP.lower(), "")
        if not ts_raw.isdigit():
            return Rejection(401, MSG_UNAUTHORIZED, "bad_timestamp")
        timestamp_ms = int(ts_raw)

        try:
            signature = base64.b64decode(headers.get(HEADER_SIGNATURE.lower(), ""), validate=True)
        except (binascii.Error, ValueError):
            return Rejection(401, MSG_UNAUTHORIZED, "bad_signature_encoding")

        message = build_message(ts_raw, method, path, query, body)
        try:
            public_key.verify(signature, message)
        except InvalidSignature:
            return Rejection(401, MSG_UNAUTHORIZED, "invalid_signature")

        now = self._config.now_ms()
        if timestamp_ms > now + self._config.future_tolerance_ms:
            return Rejection(409, MSG_TIMESTAMP_FUTURE, "timestamp_future")
        if timestamp_ms < now - self._config.past_tolerance_ms:
            return Rejection(409, MSG_TIMESTAMP_STALE, "timestamp_stale")
        return None


async def _read_body(receive: Receive) -> bytes:
    chunks: list[bytes] = []
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            break
        chunks.append(message.get("body", b""))
        if not message.get("more_body", False):
            break
    return b"".join(chunks)


class SignatureMiddleware:
    """Pure-ASGI middleware: verifies before routing, so unknown protected paths also get 401."""

    def __init__(self, app: ASGIApp, verifier: RequestVerifier, config: EmulatorConfig):
        self._app = app
        self._verifier = verifier
        self._config = config

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self._verifier.is_protected(scope["path"]):
            await self._app(scope, receive, send)
            return

        body = await _read_body(receive)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        rejection = self._verifier.verify(
            scope["method"], scope["path"], scope.get("query_string", b""), body, headers
        )
        if rejection is not None:
            log.info(
                "auth rejected reason=%s status=%d method=%s path=%s key=%s sig=%s",
                rejection.reason,
                rejection.status,
                scope["method"],
                scope["path"],
                redact(headers.get(HEADER_API_KEY.lower())),
                redact(headers.get(HEADER_SIGNATURE.lower()), keep=8),
            )
            await _send_json(
                send, rejection.status, error_body(rejection.message, self._config.now_ms())
            )
            return

        replayed = False

        async def receive_replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self._app(scope, receive_replay, send)


async def _send_json(send: Send, status: int, payload: Mapping[str, Any]) -> None:
    raw = orjson.dumps(payload)
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(raw)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": raw, "more_body": False})
