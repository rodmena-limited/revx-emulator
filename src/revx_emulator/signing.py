"""Revolut X request signing, shared by the verifier and by client-side helpers.

Message = ``timestamp_ms + METHOD + path (from ``/api``) + query (no '?') + body``,
signed with Ed25519 (pure, no prehash) and base64-encoded (standard alphabet).
Confirmed against the venue's own TypeScript client (``api/src/auth/signer.ts``):
``const message = `${timestamp}${method.toUpperCase()}${path}${query}${body}```.
"""

from __future__ import annotations

import base64

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

HEADER_API_KEY = "X-Revx-API-Key"
HEADER_TIMESTAMP = "X-Revx-Timestamp"
HEADER_SIGNATURE = "X-Revx-Signature"


def build_message(
    timestamp_ms: int | str,
    method: str,
    path: str,
    query: str | bytes = "",
    body: bytes | str = b"",
) -> bytes:
    q = query.encode() if isinstance(query, str) else query
    b = body.encode() if isinstance(body, str) else body
    return f"{timestamp_ms}{method.upper()}{path}".encode() + q + b


def sign_message(private_key: Ed25519PrivateKey, message: bytes) -> str:
    return base64.b64encode(private_key.sign(message)).decode()


def auth_headers(
    api_key: str,
    private_key: Ed25519PrivateKey,
    timestamp_ms: int,
    method: str,
    path: str,
    query: str = "",
    body: bytes = b"",
) -> dict[str, str]:
    signature = sign_message(private_key, build_message(timestamp_ms, method, path, query, body))
    return {
        HEADER_API_KEY: api_key,
        HEADER_TIMESTAMP: str(timestamp_ms),
        HEADER_SIGNATURE: signature,
    }


def generate_keypair() -> tuple[bytes, bytes]:
    """Return ``(private_pem, public_pem)`` for a fresh Ed25519 pair (PKCS8 / SPKI)."""
    private_key = Ed25519PrivateKey.generate()
    private_pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public_pem = private_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return private_pem, public_pem
