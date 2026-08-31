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
ACCOUNT_REGION = "UK"  # measured: the account's /1.0 book == public region=UK book
FEEDS: tuple[str, ...] = ("fixtures", "synthetic", "replay", "redis")
FILL_MODELS: tuple[str, ...] = ("trade_through", "queue", "intensity", "predatory")
DAY_WINDOWS: tuple[str, ...] = ("rolling", "utc")
DUPLICATE_MODES: tuple[str, ...] = ("reject", "accept")
POST_ONLY_REJECT_MODES: tuple[str, ...] = ("ack_rejected", "http_400")
DEFAULT_SYMBOLS: tuple[str, ...] = ("BTC-USD", "ETH-USD")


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


def _choice(value: str, allowed: tuple[str, ...], what: str) -> None:
    if value not in allowed:
        raise ValueError(f"{what} must be one of {allowed}, got {value!r}")


@dataclass(frozen=True)
class LimitsConfig:
    """Venue rate-limit rules measured 2026-08-25 (see README). ``enabled=False`` turns every
    bucket off (the packaged tests do that except the limit tests themselves)."""

    enabled: bool = True
    place_per_s: int = 10
    place_per_day: int = 1_000
    day_window: str = "rolling"  # rolling | utc
    replace_per_s: int = 10
    replace_counts_as_placement: bool = True  # base case: a PUT also spends a placement
    cancel_per_s: int = 100
    cancel_per_min: int = 1_000
    public_per_s: int = 1  # per public endpoint; UK/EEA books share one bucket
    md_auth_per_s: int = 100
    md_auth_per_min: int = 1_000

    def __post_init__(self) -> None:
        _choice(self.day_window, DAY_WINDOWS, "day_window")
        for name in (
            "place_per_s",
            "place_per_day",
            "replace_per_s",
            "cancel_per_s",
            "cancel_per_min",
            "public_per_s",
            "md_auth_per_s",
            "md_auth_per_min",
        ):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be positive")

    def to_wire(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "place_per_s": self.place_per_s,
            "place_per_day": self.place_per_day,
            "day_window": self.day_window,
            "replace_per_s": self.replace_per_s,
            "replace_counts_as_placement": self.replace_counts_as_placement,
            "cancel_per_s": self.cancel_per_s,
            "cancel_per_min": self.cancel_per_min,
            "public_per_s": self.public_per_s,
            "md_auth_per_s": self.md_auth_per_s,
            "md_auth_per_min": self.md_auth_per_min,
        }


@dataclass(frozen=True)
class FeedConfig:
    """Where market data comes from. The emulator never reads the venue itself."""

    kind: str = "fixtures"
    seed: int = 0  # synthetic random walk
    step_ms: int = 500  # synthetic: one book/tape step per 500 ms of emulator time
    replay_dir: Path | None = None
    replay_speed: float = 1.0
    redis_url: str = "redis://127.0.0.1:6379/2"
    symbols: tuple[str, ...] = DEFAULT_SYMBOLS  # path spelling, redis/synthetic feeds
    pump_interval_ms: int = 0  # background pump; 0 = only on requests / admin advance

    def __post_init__(self) -> None:
        _choice(self.kind, FEEDS, "feed kind")
        if self.kind == "replay" and self.replay_dir is None:
            raise ValueError("replay feed needs replay_dir")
        if self.step_ms <= 0 or self.replay_speed <= 0 or self.pump_interval_ms < 0:
            raise ValueError("step_ms/replay_speed must be positive, pump_interval_ms >= 0")

    def to_wire(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "seed": self.seed,
            "step_ms": self.step_ms,
            "replay_dir": None if self.replay_dir is None else str(self.replay_dir),
            "replay_speed": self.replay_speed,
            "redis_url": _redact_url(self.redis_url),
            "symbols": list(self.symbols),
            "pump_interval_ms": self.pump_interval_ms,
        }


def _redact_url(url: str) -> str:
    """``redis://:secret@host/2`` -> ``redis://***@host/2`` (never echo a password)."""
    scheme, sep, rest = url.partition("://")
    if not sep or "@" not in rest:
        return url
    return f"{scheme}://***@{rest.rsplit('@', 1)[1]}"


@dataclass(frozen=True)
class EngineConfig:
    """Matching engine and fill-model switches."""

    fill_model: str = "queue"  # the ACTIVE model; the other two run in shadow
    seed: int = 0  # ids + intensity model RNG
    duplicate_client_order_id: str = "reject"  # reject (409, spends a placement) | accept
    post_only_reject_mode: str = "ack_rejected"  # ack_rejected | http_400 (fixture pending #18)
    maker_fee_bps: Decimal = Decimal("0")
    taker_fee_bps: Decimal = Decimal("9")
    intensity_a: float = 0.2  # lambda(delta) = A * exp(-k * delta_bps), per second
    intensity_k: float = 0.05
    tape_cap: int = 20_000

    def __post_init__(self) -> None:
        _choice(self.fill_model, FILL_MODELS, "fill_model")
        _choice(self.duplicate_client_order_id, DUPLICATE_MODES, "duplicate_client_order_id")
        _choice(self.post_only_reject_mode, POST_ONLY_REJECT_MODES, "post_only_reject_mode")
        if self.taker_fee_bps < 0 or self.maker_fee_bps < 0:
            raise ValueError("fees must be non-negative")
        if self.intensity_a < 0 or self.intensity_k < 0 or self.tape_cap <= 0:
            raise ValueError("intensity parameters must be non-negative, tape_cap positive")

    def to_wire(self) -> dict[str, Any]:
        return {
            "fill_model": self.fill_model,
            "seed": self.seed,
            "duplicate_client_order_id": self.duplicate_client_order_id,
            "post_only_reject_mode": self.post_only_reject_mode,
            "maker_fee_bps": _wire(self.maker_fee_bps),
            "taker_fee_bps": _wire(self.taker_fee_bps),
            "intensity_a": self.intensity_a,
            "intensity_k": self.intensity_k,
        }


@dataclass(frozen=True)
class EmulatorConfig:
    fixtures_dir: Path = field(default_factory=packaged_fixtures_dir)
    api_keys: Mapping[str, Ed25519PublicKey] = field(default_factory=dict)
    balances: tuple[Balance, ...] = DEFAULT_BALANCES
    default_region: str = DEFAULT_REGION  # public endpoints when ``region`` is omitted
    account_region: str = ACCOUNT_REGION  # the book the account trades on and /1.0 serves
    # Measured 2026-08-25: +4.5 s accepted, +5 s -> 409; -30 s accepted, -45 s -> 409. The
    # exact edges are between those points; we accept the measured-OK values and reject beyond.
    future_tolerance_ms: int = 4_500
    past_tolerance_ms: int = 30_000
    now_ms: Callable[[], int] = default_now_ms
    limits: LimitsConfig = LimitsConfig()
    feed: FeedConfig = FeedConfig()
    engine: EngineConfig = EngineConfig()

    def __post_init__(self) -> None:
        if self.default_region not in REGIONS:
            raise ValueError(f"default_region must be one of {REGIONS}")
        if self.account_region not in REGIONS:
            raise ValueError(f"account_region must be one of {REGIONS}")
        if self.future_tolerance_ms < 0 or self.past_tolerance_ms < 0:
            raise ValueError("tolerances must be non-negative")
