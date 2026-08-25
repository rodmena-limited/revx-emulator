"""Signature verification: accept a correctly signed request, reject every documented failure.

Signing in these tests is spelled out literally (tests/conftest.sign_literal), not via the
emulator's own helper, so a mismatch between our message construction and the venue's
documented one would fail here.
"""

from __future__ import annotations

import base64
import logging

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from revx_emulator.auth import RequestVerifier
from revx_emulator.config import EmulatorConfig
from tests.conftest import API_KEY, Clock, sign_literal

BALANCES = "/api/1.0/balances"


def test_valid_signature_returns_balances(
    client: TestClient, private_key: Ed25519PrivateKey, clock: Clock
) -> None:
    resp = client.get(BALANCES, headers=sign_literal(private_key, clock.now_ms, "GET", BALANCES))
    assert resp.status_code == 200, resp.text
    rows = resp.json()
    assert rows[0] == {
        "currency": "USD",
        "available": "500.00",
        "reserved": "0.00",
        "total": "500.00",
    }
    assert rows[1] == {
        "currency": "BTC",
        "available": "0.00100000",
        "reserved": "0.00050000",
        "total": "0.00150000",
    }
    assert rows[2]["staked"] == "0.05000000" and rows[2]["total"] == "0.15000000"
    assert all(isinstance(v, str) for row in rows for v in row.values()), (
        "money is never a JSON number"
    )


def test_public_routes_need_no_auth(client: TestClient) -> None:
    assert client.get("/api/1.0/public/configuration/pairs").status_code == 200
    assert client.get("/api/2.0/public/order-book/BTC-USD").status_code == 200


def test_missing_headers_401(client: TestClient) -> None:
    resp = client.get(BALANCES)
    assert resp.status_code == 401
    assert list(resp.json()) == ["message", "error_id", "timestamp"]
    assert resp.json()["message"] == "Unauthorized"


def test_unknown_api_key_401(
    client: TestClient, private_key: Ed25519PrivateKey, clock: Clock
) -> None:
    headers = sign_literal(private_key, clock.now_ms, "GET", BALANCES, api_key="f" * 64)
    assert client.get(BALANCES, headers=headers).status_code == 401


def test_tampered_signature_401(
    client: TestClient, private_key: Ed25519PrivateKey, clock: Clock
) -> None:
    headers = sign_literal(private_key, clock.now_ms, "GET", BALANCES)
    raw = bytearray(base64.b64decode(headers["X-Revx-Signature"]))
    raw[0] ^= 0x01
    headers["X-Revx-Signature"] = base64.b64encode(bytes(raw)).decode()
    assert client.get(BALANCES, headers=headers).status_code == 401
    headers["X-Revx-Signature"] = "not base64!"
    assert client.get(BALANCES, headers=headers).status_code == 401
    # a valid signature from a key the emulator does not know
    stranger = sign_literal(Ed25519PrivateKey.generate(), clock.now_ms, "GET", BALANCES)
    assert client.get(BALANCES, headers=stranger).status_code == 401


def test_future_timestamp_409_at_boundary(
    client: TestClient, private_key: Ed25519PrivateKey, clock: Clock, config: EmulatorConfig
) -> None:
    """Measured 2026-08-25: +4.5 s accepted, +5 s -> 409. The literals are sent as requests so
    the test cannot follow a drifting config value."""
    assert config.future_tolerance_ms == 4_500
    plus_4500 = sign_literal(private_key, clock.now_ms + 4_500, "GET", BALANCES)
    assert client.get(BALANCES, headers=plus_4500).status_code == 200
    plus_5000 = sign_literal(private_key, clock.now_ms + 5_000, "GET", BALANCES)
    assert client.get(BALANCES, headers=plus_5000).status_code == 409
    resp = client.get(
        BALANCES, headers=sign_literal(private_key, clock.now_ms + 4_501, "GET", BALANCES)
    )
    assert resp.status_code == 409, "the edge is the measured-OK value: one ms past it is refused"
    assert resp.json()["message"] == "Request timestamp is in the future"
    assert list(resp.json()) == ["message", "error_id", "timestamp"]


def test_stale_timestamp_409_at_boundary(
    client: TestClient, private_key: Ed25519PrivateKey, clock: Clock, config: EmulatorConfig
) -> None:
    """Measured 2026-08-25: -30 s accepted, -45 s -> 409 (like the future case)."""
    assert config.past_tolerance_ms == 30_000
    minus_30s = sign_literal(private_key, clock.now_ms - 30_000, "GET", BALANCES)
    assert client.get(BALANCES, headers=minus_30s).status_code == 200
    stale = client.get(
        BALANCES, headers=sign_literal(private_key, clock.now_ms - 30_001, "GET", BALANCES)
    )
    assert stale.status_code == 409
    assert stale.json()["message"] == "Request timestamp is too old"
    minus_45s = sign_literal(private_key, clock.now_ms - 45_000, "GET", BALANCES)
    assert client.get(BALANCES, headers=minus_45s).status_code == 409
    # the clock is the emulator's: move it forward and the same request goes stale
    fresh = sign_literal(private_key, clock.now_ms, "GET", BALANCES)
    assert client.get(BALANCES, headers=fresh).status_code == 200
    clock.now_ms += config.past_tolerance_ms + 1
    assert client.get(BALANCES, headers=fresh).status_code == 409


def test_path_must_start_at_api(
    client: TestClient, private_key: Ed25519PrivateKey, clock: Clock
) -> None:
    """Negative control for the message construction: signing '/1.0/balances' is not enough."""
    headers = sign_literal(private_key, clock.now_ms, "GET", "/1.0/balances")
    assert client.get(BALANCES, headers=headers).status_code == 401


def test_query_string_is_signed(
    client: TestClient, private_key: Ed25519PrivateKey, clock: Clock
) -> None:
    path, query = "/api/1.0/orders/active", "symbols=BTC-USD"
    ok = sign_literal(private_key, clock.now_ms, "GET", path, query)
    resp = client.get(f"{path}?{query}", headers=ok)
    assert resp.status_code == 200, "auth passed; the route answered"
    assert resp.json() == {"data": [], "metadata": {"next_cursor": "", "timestamp": clock.now_ms}}
    unsigned_query = sign_literal(private_key, clock.now_ms, "GET", path)
    assert client.get(f"{path}?{query}", headers=unsigned_query).status_code == 401


def test_body_is_signed(client: TestClient, private_key: Ed25519PrivateKey, clock: Clock) -> None:
    path = "/api/1.0/orders"
    body = (
        b'{"client_order_id":"7d0b2a52-0f5e-4d9f-9d2c-2f6b3c1a9e11",'
        b'"symbol":"BTC-USD","side":"buy"}'
    )
    ok = sign_literal(private_key, clock.now_ms, "POST", path, body=body)
    resp = client.post(path, content=body, headers={**ok, "content-type": "application/json"})
    assert resp.status_code == 400, "auth passed; the engine rejected the incomplete body"
    assert "order_configuration" in resp.json()["message"]
    other = body.replace(b'"buy"', b'"sell"')
    assert (
        client.post(
            path, content=other, headers={**ok, "content-type": "application/json"}
        ).status_code
        == 401
    )


def test_unknown_protected_path_requires_auth(
    client: TestClient, private_key: Ed25519PrivateKey, clock: Clock
) -> None:
    path = "/api/1.0/does-not-exist"
    assert client.get(path).status_code == 401
    assert (
        client.get(path, headers=sign_literal(private_key, clock.now_ms, "GET", path)).status_code
        == 404
    )


def test_rejection_log_redacts_secrets(
    client: TestClient,
    private_key: Ed25519PrivateKey,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    headers = sign_literal(
        private_key, clock.now_ms, "GET", "/1.0/balances"
    )  # wrong path -> rejected
    with caplog.at_level(logging.INFO, logger="revx_emulator.auth"):
        client.get(BALANCES, headers=headers)
    assert "auth rejected reason=invalid_signature" in caplog.text, (
        "known positive: the rejection was logged"
    )
    assert headers["X-Revx-Signature"] not in caplog.text
    assert API_KEY not in caplog.text
    assert API_KEY[:6] in caplog.text and headers["X-Revx-Signature"][:8] in caplog.text


def test_signature_is_checked_before_clock(
    private_key: Ed25519PrivateKey, clock: Clock, config: EmulatorConfig
) -> None:
    """Documented assumption: a future timestamp with a bad signature is 401, not 409."""
    verifier = RequestVerifier(config)
    future = clock.now_ms + config.future_tolerance_ms + 1
    headers = {k.lower(): v for k, v in sign_literal(private_key, future, "GET", BALANCES).items()}
    assert verifier.verify("GET", BALANCES, b"", b"", headers) is not None
    assert verifier.verify("GET", BALANCES, b"", b"", headers).status == 409  # type: ignore[union-attr]
    headers["x-revx-signature"] = headers["x-revx-signature"][:-4] + "AAAA"
    rejection = verifier.verify("GET", BALANCES, b"", b"", headers)
    assert rejection is not None and rejection.status == 401
    assert RequestVerifier.is_protected("/api/1.0/public/tickers") is False
    assert RequestVerifier.is_protected("/api/2.0/public/order-book/BTC-USD") is False
    assert RequestVerifier.is_protected("/api/1.0/balances") is True
