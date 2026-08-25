"""Emulator configuration: fixtures location, API keys, balances, clock and tolerances.

Money is ``Decimal`` end to end; the wire form is the string the venue sends.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

REGIONS: tuple[str, ...] = ("UK", "EEA")
DEFAULT_REGION = "EEA"  # measured: region omitted -> metadata.region == "EEA"


def default_now_ms() -> int:
    return time.time_ns() // 1_000_000


def packaged_fixtures_dir() -> Path:
    return Path(__file__).resolve().parent / "fixtures"


def _decimal(value: Any, field_name: str) -> Decimal:
    if isinstance(value, float):
        raise ValueError(f"{field_name}: floats are not accepted for money, send a string")
    try:
        d = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"{field_name}: not a decimal: {value!r}") from exc
    if not d.is_finite() or d < 0:
        raise ValueError(f"{field_name}: must be a finite non-negative decimal, got {value!r}")
    return d


def _wire(d: Decimal) -> str:
    return format(d, "f")


@dataclass(frozen=True)
class Balance:
    """One row of ``GET /api/1.0/balances``: currency/available/reserved[/staked]/total."""

    currency: str
    available: Decimal
    reserved: Decimal
    staked: Decimal | None = None

    @property
    def total(self) -> Decimal:
        return self.available + self.reserved + (self.staked or Decimal(0))

    def to_wire(self) -> dict[str, str]:
        row = {
            "currency": self.currency,
            "available": _wire(self.available),
            "reserved": _wire(self.reserved),
        }
        if self.staked is not None:
            row["staked"] = _wire(self.staked)
        row["total"] = _wire(self.total)
        return row


def parse_balances(rows: Sequence[Mapping[str, Any]]) -> tuple[Balance, ...]:
    out: list[Balance] = []
    seen: set[str] = set()
    for row in rows:
        currency = str(row.get("currency", "")).strip().upper()
        if not currency:
            raise ValueError("balance row without currency")
        if currency in seen:
            raise ValueError(f"duplicate balance row for {currency}")
        seen.add(currency)
        staked = row.get("staked")
        bal = Balance(
            currency=currency,
            available=_decimal(row.get("available", "0"), f"{currency}.available"),
            reserved=_decimal(row.get("reserved", "0"), f"{currency}.reserved"),
            staked=None if staked is None else _decimal(staked, f"{currency}.staked"),
        )
        if "total" in row and _decimal(row["total"], f"{currency}.total") != bal.total:
            raise ValueError(f"{currency}: total must equal available + reserved (+ staked)")
        out.append(bal)
    return tuple(out)


DEFAULT_BALANCES: tuple[Balance, ...] = parse_balances(
    [{"currency": "USD", "available": "500.00", "reserved": "0.00"}]
)


def load_public_key(pem: str | bytes) -> Ed25519PublicKey:
    data = pem.encode() if isinstance(pem, str) else pem
    key = serialization.load_pem_public_key(data)
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError("API key public key must be Ed25519")
    return key


def parse_keys(
    mapping: Mapping[str, Any], base_dir: Path | None = None
) -> dict[str, Ed25519PublicKey]:
    """``{api_key: PEM-text-or-path}`` -> ``{api_key: Ed25519PublicKey}``.

    Keys starting with ``_`` are comments and skipped.
    """
    keys: dict[str, Ed25519PublicKey] = {}
    for api_key, value in mapping.items():
        if api_key.startswith("_"):
            continue
        if not isinstance(value, str):
            raise ValueError(f"key {api_key[:6]}…: value must be PEM text or a path")
        text = value
        if "BEGIN PUBLIC KEY" not in value:
            path = Path(value)
            if not path.is_absolute() and base_dir is not None:
                path = base_dir / path
            text = path.read_text()
        keys[api_key] = load_public_key(text)
    return keys


def load_keys_file(path: Path) -> dict[str, Ed25519PublicKey]:
    raw = json.loads(path.read_text())
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: expected a JSON object of api_key -> public key")
    return parse_keys(raw, base_dir=path.resolve().parent)


def load_balances_file(path: Path) -> tuple[Balance, ...]:
    raw = json.loads(path.read_text())
    if not isinstance(raw, list):
        raise ValueError(f"{path}: expected a JSON list of balance rows")
    return parse_balances(raw)


@dataclass(frozen=True)
class EmulatorConfig:
    fixtures_dir: Path = field(default_factory=packaged_fixtures_dir)
    api_keys: Mapping[str, Ed25519PublicKey] = field(default_factory=dict)
    balances: tuple[Balance, ...] = DEFAULT_BALANCES
    default_region: str = DEFAULT_REGION
    # Skew tolerances are NOT documented by the venue; these are conservative guesses to be
    # re-derived from the live skew probe (crypto-trader ticket 0009).
    future_tolerance_ms: int = 5_000
    past_tolerance_ms: int = 60_000
    now_ms: Callable[[], int] = default_now_ms

    def __post_init__(self) -> None:
        if self.default_region not in REGIONS:
            raise ValueError(f"default_region must be one of {REGIONS}")
        if self.future_tolerance_ms < 0 or self.past_tolerance_ms < 0:
            raise ValueError("tolerances must be non-negative")
