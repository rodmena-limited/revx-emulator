"""Taker execution against the feed's displayed book (market = ioc, allow_taker limits) and
request-body parsing for ``POST /1.0/orders`` / ``PUT /1.0/orders/{id}``.

Fills are planned first (a list of ``(price, quantity)`` walking the opposite side) and only
applied once the ledger has confirmed the funds, so a refused order changes nothing.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from typing import Any

from revx_emulator.errors import no_such_pair
from revx_emulator.feeds.base import Snapshot
from revx_emulator.matching.orders import ALLOW_TAKER, POST_ONLY

KNOWN_INSTRUCTIONS = frozenset({POST_ONLY, ALLOW_TAKER})


class OrderError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class OrderSpec:
    client_order_id: str
    pair: str
    side: str
    type: str  # limit | market
    price: Decimal | None
    quantity: Decimal | None
    amount: Decimal | None
    instructions: tuple[str, ...]


def snap(value: Decimal, step: Decimal, rounding: str = ROUND_FLOOR) -> Decimal:
    units, remainder = divmod(value, step)
    if remainder != 0 and rounding == ROUND_CEILING:
        units += 1
    exponent = step.as_tuple().exponent
    snapped = units * step
    return snapped.quantize(step) if isinstance(exponent, int) and exponent <= 0 else snapped


def _decimal(value: Any, name: str) -> Decimal:
    if isinstance(value, bool | float):
        raise OrderError(400, f"Invalid {name}: must be a decimal string")
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise OrderError(400, f"Invalid {name}") from exc
    if not d.is_finite() or d <= 0:
        raise OrderError(400, f"Invalid {name}: must be positive")
    return d


def _sizes(cfg: Mapping[str, Any]) -> tuple[Decimal | None, Decimal | None]:
    base = cfg.get("base_size")
    quote = cfg.get("quote_size")
    if (base is None) == (quote is None):
        raise OrderError(400, "Exactly one of base_size or quote_size is required")
    if base is not None:
        return _decimal(base, "base_size"), None
    return None, _decimal(quote, "quote_size")


def _instructions(cfg: Mapping[str, Any]) -> tuple[str, ...]:
    raw = cfg.get("execution_instructions", [])
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise OrderError(400, "Invalid execution_instructions")
    unknown = set(raw) - KNOWN_INSTRUCTIONS
    if unknown:
        raise OrderError(400, f"Unknown execution_instructions: {sorted(unknown)}")
    return tuple(raw)


LIMIT_KEYS = frozenset({"base_size", "quote_size", "price", "execution_instructions"})
MARKET_KEYS = frozenset({"base_size", "quote_size"})


def parse_place(body: Any, pairs: Mapping[str, Mapping[str, Any]]) -> OrderSpec:
    if not isinstance(body, Mapping):
        raise OrderError(400, "Request body must be a JSON object")
    client_id = body.get("client_order_id")
    if not isinstance(client_id, str) or not client_id.strip():
        raise OrderError(400, "Missing client_order_id")
    symbol = str(body.get("symbol") or "")
    pair = symbol.replace("-", "/").upper()
    if pair not in pairs:
        raise OrderError(400, no_such_pair(symbol))
    side = str(body.get("side") or "").lower()
    if side not in ("buy", "sell"):
        raise OrderError(400, "Invalid side")
    config = body.get("order_configuration")
    if not isinstance(config, Mapping) or len(config) != 1:
        raise OrderError(400, "order_configuration must hold exactly one of limit or market")
    kind, cfg = next(iter(config.items()))
    if kind not in ("limit", "market") or not isinstance(cfg, Mapping):
        raise OrderError(400, "order_configuration must be limit or market")
    quantity, amount = _sizes(cfg)
    price: Decimal | None = None
    instructions: tuple[str, ...] = ()
    if kind == "limit":
        _only_keys(cfg, LIMIT_KEYS, "limit")
        price = _decimal(cfg.get("price"), "price")
        instructions = _instructions(cfg)
    else:
        if "execution_instructions" in cfg or "price" in cfg:
            raise OrderError(400, "market orders take no price or execution_instructions")
        _only_keys(cfg, MARKET_KEYS, "market")
    return OrderSpec(client_id, pair, side, kind, price, quantity, amount, instructions)


def _only_keys(cfg: Mapping[str, Any], allowed: frozenset[str], kind: str) -> None:
    """Measured: ``time_in_force`` cannot be set (limit = gtc, market = ioc). Unknown keys are
    refused rather than silently accepted; the venue's message text is assumed."""
    unknown = sorted(set(cfg) - allowed)
    if unknown:
        raise OrderError(400, f"Unknown order_configuration.{kind} field: {', '.join(unknown)}")


def parse_replace(body: Any, parent_pair: str, parent_side: str) -> OrderSpec:
    if not isinstance(body, Mapping):
        raise OrderError(400, "Request body must be a JSON object")
    client_id = body.get("client_order_id")
    if not isinstance(client_id, str) or not client_id.strip():
        raise OrderError(400, "Missing client_order_id")
    quantity, amount = _sizes(body)
    price = _decimal(body.get("price"), "price")
    return OrderSpec(
        client_id, parent_pair, parent_side, "limit", price, quantity, amount, _instructions(body)
    )


def validate_limit(
    spec: OrderSpec, quote_step: Decimal, base_step: Decimal, min_notional: Decimal
) -> tuple[Decimal, Decimal]:
    """``(price, base quantity)`` on the venue's grid, or 400."""
    assert spec.price is not None
    if spec.price % quote_step != 0:
        raise OrderError(400, "Invalid price: not a multiple of quote_step")
    if spec.quantity is not None:
        qty = spec.quantity
        if qty % base_step != 0:
            raise OrderError(400, "Invalid base_size: not a multiple of base_step")
    else:
        assert spec.amount is not None
        qty = snap(spec.amount / spec.price, base_step)
    if qty <= 0 or spec.price * qty < min_notional:
        raise OrderError(400, f"Order size below minimum notional {format(min_notional, 'f')}")
    return spec.price, qty


def plan_taker(
    snapshot: Snapshot | None,
    side: str,
    *,
    base_qty: Decimal | None,
    quote_amount: Decimal | None,
    limit_price: Decimal | None,
    base_step: Decimal,
) -> list[tuple[Decimal, Decimal]]:
    """Walk the opposite side best-first. Buys walk asks up to ``limit_price``, sells walk bids
    down to it; ``quote_amount`` sizes the order in quote currency."""
    if snapshot is None:
        return []
    levels = snapshot.asks if side == "buy" else snapshot.bids
    plan: list[tuple[Decimal, Decimal]] = []
    remaining_base = base_qty
    remaining_quote = quote_amount
    for level in levels:
        if limit_price is not None and (
            (side == "buy" and level.price > limit_price)
            or (side == "sell" and level.price < limit_price)
        ):
            break
        if remaining_base is not None:
            qty = min(level.quantity, remaining_base)
        else:
            assert remaining_quote is not None
            rounding = ROUND_FLOOR if side == "buy" else ROUND_CEILING
            qty = min(level.quantity, snap(remaining_quote / level.price, base_step, rounding))
        if qty <= 0:
            break
        plan.append((level.price, qty))
        if remaining_base is not None:
            remaining_base -= qty
            if remaining_base <= 0:
                break
        else:
            assert remaining_quote is not None
            remaining_quote -= level.price * qty
            if remaining_quote <= 0:
                break
    return plan
