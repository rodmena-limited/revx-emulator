"""Authenticated (``/1.0``) wire shapes, recorded 2026-08-25 (revx-client ``tests/fixtures/auth_*``)

Book levels: ``aid, anm, s, p, pc, pn, q, qc, qn, ve, no, ts, pdt`` (``s`` = ``BUYI``/``SELL``,
``no`` a STRING, ``pdt`` = the book timestamp). Trades: ``tdt, aid, anm, p, pc, pn, q, qc, qn,
ve, pdt, vp, tid, s`` (``tid`` = 32-hex UUID without dashes, ``s`` lower-case). Fills
(``orders/fills``, ``trades/private``) use the terse keys ``tid/oid/p/q/s/im/tdt`` (docs) plus
the asset/currency columns; the only recording is the empty page, so the row order is assumed.
Key order matters: the conformance suite compares it against the recordings.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from revx_emulator.state import Level, Trade

VENUE = "REVX"
BUY_CODE = "BUYI"  # recorded: bids carry ``BUYI``, not ``BUY``
SELL_CODE = "SELL"


def split_pair(pair: str) -> tuple[str, str]:
    base, _, quote = pair.partition("/")
    return base, quote


def hex_trade_id(trade_id: str) -> str:
    """Public ``id`` (dashed UUID) -> authenticated ``tid`` (32 hex, no dashes)."""
    return trade_id.replace("-", "") if len(trade_id) == 36 else trade_id


def auth_level(
    pair: str, side: str, level: Level, ts: int, names: dict[str, str]
) -> dict[str, Any]:
    base, quote = split_pair(pair)
    return {
        "aid": base,
        "anm": names.get(base, base),
        "s": BUY_CODE if side == "buy" else SELL_CODE,
        "p": level["price"],
        "pc": quote,
        "pn": "MONE",
        "q": level["quantity"],
        "qc": base,
        "qn": "UNIT",
        "ve": VENUE,
        "no": str(level["count"]),
        "ts": "CLOB",
        "pdt": ts,
    }


def auth_trade(pair: str, trade: Trade, names: dict[str, str]) -> dict[str, Any]:
    base, quote = split_pair(pair)
    ts = int(trade["timestamp"])
    return {
        "tdt": ts,
        "aid": base,
        "anm": names.get(base, base),
        "p": trade["price"],
        "pc": quote,
        "pn": "MONE",
        "q": trade["quantity"],
        "qc": base,
        "qn": "UNIT",
        "ve": VENUE,
        "pdt": ts,
        "vp": VENUE,
        "tid": hex_trade_id(str(trade["id"])),
        "s": str(trade["side"]).lower(),
    }


def fill_row(
    *,
    pair: str,
    trade_id: str,
    order_id: str,
    price: Decimal,
    quantity: Decimal,
    side: str,
    is_maker: bool,
    ts: int,
) -> dict[str, Any]:
    """One private-trade / order-fill row. No fee fields (fees live on the order object)."""
    base, quote = split_pair(pair)
    return {
        "tid": hex_trade_id(trade_id),
        "oid": order_id,
        "p": format(price, "f"),
        "q": format(quantity, "f"),
        "s": side,
        "im": is_maker,
        "tdt": ts,
        "pdt": ts,
        "aid": base,
        "pc": quote,
        "qc": base,
        "ve": VENUE,
    }
