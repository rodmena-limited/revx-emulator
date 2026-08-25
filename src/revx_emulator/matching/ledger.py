"""Balances with ``available`` / ``reserved`` accounting (Decimal end to end).

Bids reserve the quote currency (``price * quantity``); asks reserve the base. A fill moves
value out of ``reserved`` (resting orders) or ``available`` (taker executions); fees are taken
in the quote currency. Balances that were never configured start at zero.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from revx_emulator.config import Balance

__all__ = ["Account", "Balance", "InsufficientFunds", "Ledger", "fmt"]


class InsufficientFunds(Exception):
    def __init__(self, currency: str, needed: Decimal, available: Decimal) -> None:
        super().__init__(
            f"insufficient {currency}: need {format(needed, 'f')}, have {format(available, 'f')}"
        )
        self.currency = currency
        self.needed = needed
        self.available = available


def fmt(value: Decimal, min_scale: int) -> str:
    """Plain decimal string with at least ``min_scale`` decimals and no exponent artefacts
    (``7.900000`` from Decimal arithmetic renders as ``7.90`` for a 2-dp currency)."""
    text = format(value.normalize(), "f")
    if text.startswith("-") and Decimal(text) == 0:
        text = text[1:]
    whole, _, frac = text.partition(".")
    if len(frac) < min_scale:
        frac = frac.ljust(min_scale, "0")
    return f"{whole}.{frac}" if frac else whole


@dataclass
class Account:
    currency: str
    available: Decimal
    reserved: Decimal
    staked: Decimal | None = None
    scale: int = 2

    def to_wire(self) -> dict[str, str]:
        row = {
            "currency": self.currency,
            "available": fmt(self.available, self.scale),
            "reserved": fmt(self.reserved, self.scale),
        }
        if self.staked is not None:
            row["staked"] = fmt(self.staked, self.scale)
        row["total"] = fmt(self.available + self.reserved + (self.staked or Decimal(0)), self.scale)
        return row


def _scale(value: Decimal) -> int:
    exponent = value.as_tuple().exponent
    return max(0, -exponent) if isinstance(exponent, int) else 0


def _split(pair: str) -> tuple[str, str]:
    base, _, quote = pair.partition("/")
    return base, quote


class Ledger:
    def __init__(self, balances: Sequence[Balance]) -> None:
        self._initial = tuple(balances)
        self.accounts: dict[str, Account] = {}
        self.reset()

    def reset(self) -> None:
        self.accounts = {
            b.currency: Account(
                b.currency, b.available, b.reserved, b.staked, scale=_scale(b.available)
            )
            for b in self._initial
        }

    def account(self, currency: str) -> Account:
        acct = self.accounts.get(currency)
        if acct is None:
            acct = self.accounts[currency] = Account(currency, Decimal(0), Decimal(0))
        return acct

    def reserve(self, currency: str, amount: Decimal) -> None:
        acct = self.account(currency)
        if amount > acct.available:
            raise InsufficientFunds(currency, amount, acct.available)
        acct.available -= amount
        acct.reserved += amount

    def release(self, currency: str, amount: Decimal) -> None:
        acct = self.account(currency)
        moved = min(amount, acct.reserved)
        acct.reserved -= moved
        acct.available += moved

    def require(self, currency: str, amount: Decimal) -> None:
        acct = self.account(currency)
        if amount > acct.available:
            raise InsufficientFunds(currency, amount, acct.available)

    def settle(
        self,
        pair: str,
        side: str,
        price: Decimal,
        quantity: Decimal,
        fee: Decimal,
        *,
        from_reserved: bool,
    ) -> None:
        """Move value for one fill. ``from_reserved``: the order had reserved its outflow
        (resting limit); taker executions pay from ``available`` directly."""
        base, quote = _split(pair)
        notional = price * quantity
        if side == "buy":
            self._pay(quote, notional, from_reserved)
            self.account(quote).available -= fee  # fees are never part of a reservation
            self.account(base).available += quantity
        else:
            self._pay(base, quantity, from_reserved)
            self.account(quote).available += notional - fee

    def _pay(self, currency: str, amount: Decimal, from_reserved: bool) -> None:
        acct = self.account(currency)
        if from_reserved:
            taken = min(amount, acct.reserved)
            acct.reserved -= taken
            acct.available -= amount - taken  # a fill above the reservation, if any
        else:
            acct.available -= amount

    def to_wire(self) -> list[dict[str, str]]:
        return [a.to_wire() for a in self.accounts.values()]

    def summary(self) -> dict[str, Any]:
        return {c: a.to_wire() for c, a in self.accounts.items()}
