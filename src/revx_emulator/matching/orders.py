"""Order and fill records plus the deterministic id scheme.

Ids: ``venue_order_id`` is a UUID derived from ``sha256(seed:order:n)`` (v4 layout) and trade
ids are ``uuid3`` over ``seed:trade:n`` (the venue mints v3 trade ids); ``n`` is a per-instance
counter, so the same seed and the same request sequence reproduce the same ids. An UNSEEDED
minter (seed 0) folds a per-instance nonce in, so ids never repeat across restarts (#47).
"""

from __future__ import annotations

import enum
import hashlib
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

TRADE_NAMESPACE = uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8")  # RFC 4122 DNS namespace
POST_ONLY = "post_only"
ALLOW_TAKER = "allow_taker"


class OrderState(enum.StrEnum):
    pending_new = "pending_new"
    new = "new"
    partially_filled = "partially_filled"
    filled = "filled"
    cancelled = "cancelled"
    rejected = "rejected"
    replaced = "replaced"


OPEN_STATES = frozenset({OrderState.pending_new, OrderState.new, OrderState.partially_filled})


def wire(value: Decimal | None) -> str | None:
    """Plain decimal string keeping the caller's scale (``79100.00`` stays ``79100.00``)."""
    return None if value is None else format(value, "f")


def wire_calc(value: Decimal | None) -> str | None:
    """Computed values are normalised so ``0.00010 - 0.00004`` renders as ``0.00006`` and zero
    as ``0`` (Decimal arithmetic would otherwise carry artefact scales)."""
    if value is None:
        return None
    text = format(value.normalize(), "f")
    return "0" if text in ("-0", "0E+0") else text


@dataclass(frozen=True)
class Fill:
    seq: int
    trade_id: str  # dashed UUID
    order_id: str
    pair: str
    side: str
    price: Decimal
    quantity: Decimal
    is_maker: bool
    fee: Decimal
    ts: int
    model: str  # which fill model (or "market"/"taker") produced it

    @property
    def notional(self) -> Decimal:
        return self.price * self.quantity


@dataclass
class Order:
    id: str
    client_order_id: str
    pair: str
    side: str  # buy | sell
    type: str  # limit | market
    price: Decimal | None
    quantity: Decimal | None  # base size
    amount: Decimal | None  # quote size (market orders sized in quote)
    execution_instructions: tuple[str, ...]
    created: int
    updated: int
    status: OrderState = OrderState.new
    previous_order_id: str | None = None
    filled_quantity: Decimal = Decimal(0)
    filled_amount: Decimal = Decimal(0)
    total_fee: Decimal = Decimal(0)
    fee_currency: str = "USD"
    reserved: Decimal = Decimal(0)
    reserved_currency: str = "USD"
    fills: list[Fill] = field(default_factory=list)
    seq: int = 0  # placement sequence, breaks same-millisecond ties newest-first

    @property
    def time_in_force(self) -> str:
        return "ioc" if self.type == "market" else "gtc"

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_STATES

    @property
    def post_only(self) -> bool:
        return POST_ONLY in self.execution_instructions

    @property
    def leaves_quantity(self) -> Decimal:
        if self.quantity is None:
            return Decimal(0)
        return max(self.quantity - self.filled_quantity, Decimal(0))

    @property
    def average_fill_price(self) -> Decimal | None:
        if self.filled_quantity == 0:
            return None
        return self.filled_amount / self.filled_quantity

    @property
    def symbol_path(self) -> str:
        return self.pair.replace("/", "-")

    def to_wire(self) -> dict[str, Any]:
        avg = self.average_fill_price
        return {
            "id": self.id,
            "client_order_id": self.client_order_id,
            "symbol": self.pair,
            "side": self.side,
            "type": self.type,
            "quantity": wire(self.quantity),
            "filled_quantity": wire_calc(self.filled_quantity),
            "leaves_quantity": (
                wire_calc(self.leaves_quantity) if self.quantity is not None else None
            ),
            "amount": wire(self.amount),
            "filled_amount": wire_calc(self.filled_amount),
            "price": wire(self.price),
            "average_fill_price": wire_calc(avg),
            "total_fee": wire_calc(self.total_fee),
            "fee_currency": self.fee_currency,
            "status": self.status.value,
            "time_in_force": self.time_in_force,
            "execution_instructions": list(self.execution_instructions),
            "previous_order_id": self.previous_order_id,
            "created_date": self.created,
            "updated_date": self.updated,
        }

    def ack(self) -> dict[str, Any]:
        return {
            "venue_order_id": self.id,
            "client_order_id": self.client_order_id,
            "state": self.status.value,
        }


class IdMinter:
    """Venue order / trade ids.

    crypto-trader #47 (2026-08-27): with the default ``seed=0`` every emulator RESTART re-minted
    the same id sequence, so one ``venue_order_id`` was shared by 14 distinct client orders across
    the soak and 2,194 audit rows were dead-lettered on the trader's UNIQUE constraint. The real
    venue never reuses an id. So: an UNSEEDED minter (``seed == 0``) mixes a per-instance nonce
    into every id and is unique across restarts; an explicitly SEEDED minter stays reproducible
    (``test_ids_are_deterministic_per_seed``: same seed + same request sequence = same ids) and
    therefore repeats across restarts BY DESIGN - a replay wants exactly that.
    """

    def __init__(self, seed: int, *, nonce: str | None = None) -> None:
        self.seed = seed
        self.nonce = nonce if nonce is not None else ("" if seed else uuid.uuid4().hex)
        self.orders = 0
        self.trades = 0

    @property
    def deterministic(self) -> bool:
        return self.nonce == ""

    def reset(self) -> None:
        self.orders = 0
        self.trades = 0
        if not self.deterministic:
            self.nonce = uuid.uuid4().hex  # a reset must not re-mint the ids already handed out

    def _key(self, kind: str, n: int) -> str:
        return f"{self.seed}:{self.nonce}:{kind}:{n}" if self.nonce else f"{self.seed}:{kind}:{n}"

    def order_id(self) -> str:
        self.orders += 1
        digest = hashlib.sha256(self._key("order", self.orders).encode()).digest()
        return str(uuid.UUID(bytes=digest[:16], version=4))

    def trade_id(self) -> str:
        self.trades += 1
        return str(uuid.uuid3(TRADE_NAMESPACE, self._key("trade", self.trades)))
