"""Shared fixtures. Signing here is written out LITERALLY (not via revx_emulator.signing) so the
auth tests are not self-confirming: they assert the verifier accepts the message the venue
documents, built independently."""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from revx_emulator.app import create_app
from revx_emulator.config import (
    EmulatorConfig,
    LimitsConfig,
    packaged_fixtures_dir,
    parse_balances,
)

FIXTURES = Path(__file__).parent / "fixtures"
API_KEY = "0123456789abcdef" * 4  # 64 hex chars, like a real key id
# 2026-08-25T00:53:20Z — a few seconds after the fixtures were recorded.
FROZEN_NOW_MS = 1_787_619_200_000

SAMPLE_BALANCES: list[dict[str, str]] = [
    {"currency": "USD", "available": "500.00", "reserved": "0.00"},
    {"currency": "BTC", "available": "0.00100000", "reserved": "0.00050000"},
    {
        "currency": "ETH",
        "available": "0.10000000",
        "reserved": "0.00000000",
        "staked": "0.05000000",
    },
]


class Clock:
    def __init__(self, now_ms: int) -> None:
        self.now_ms = now_ms

    def __call__(self) -> int:
        return self.now_ms


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def fixture_json(name: str) -> Any:
    return json.loads(fixture_bytes(name))


def sign_literal(
    private_key: Ed25519PrivateKey,
    timestamp_ms: int,
    method: str,
    path: str,
    query: str = "",
    body: bytes = b"",
    api_key: str = API_KEY,
) -> dict[str, str]:
    """Headers for one request, message spelled out as the venue documents it:
    timestamp + METHOD + path-from-/api + query-without-? + minified body."""
    message = f"{timestamp_ms}{method}{path}{query}".encode() + body
    signature = base64.b64encode(private_key.sign(message)).decode()
    return {
        "X-Revx-API-Key": api_key,
        "X-Revx-Timestamp": str(timestamp_ms),
        "X-Revx-Signature": signature,
    }


@pytest.fixture
def private_key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


@pytest.fixture
def clock() -> Clock:
    return Clock(FROZEN_NOW_MS)


@pytest.fixture
def config(private_key: Ed25519PrivateKey, clock: Clock) -> EmulatorConfig:
    # Rate limits are OFF for the general suite (a frozen clock never refills a bucket);
    # tests/unit/test_limits.py switches them on explicitly.
    return EmulatorConfig(
        fixtures_dir=packaged_fixtures_dir(),
        api_keys={API_KEY: private_key.public_key()},
        balances=parse_balances(SAMPLE_BALANCES),
        now_ms=clock,
        limits=LimitsConfig(enabled=False),
    )


@pytest.fixture
def client(config: EmulatorConfig) -> Iterator[TestClient]:
    with TestClient(create_app(config)) as c:
        yield c
