"""The crypto-trader recorder's L2 codec, reproduced (``crypto_trader.data.recorder.rows``).

Lake rows (``revx_l2_25``) carry ``bid_px_i / bid_qty_i / bid_cnt_i`` (and ``ask_*``) for
i = 1..25 as INTEGERS in step units (``px / px_step``, ``qty / qty_step``) so Parquet stores
exact values; ``px_step``/``qty_step`` travel with the row as decimal strings. Redis payloads
(``book_payload``) carry the ladder as ``[price, quantity, count]`` decimal strings instead.
Both decode to the same ``Level`` ladder here; an off-step value is an error, never rounded.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from revx_emulator.feeds.base import Level, sort_levels

L2_LEVELS = 25


class CodecError(ValueError):
    """A row is not a valid L2 encoding."""


def to_units(value: Decimal, step: Decimal) -> int:
    if step <= 0:
        raise CodecError(f"step must be positive, got {step}")
    units, remainder = divmod(value, step)
    if remainder != 0:
        raise CodecError(f"{format(value, 'f')} is not a multiple of step {format(step, 'f')}")
    return int(units)


def from_units(units: int, step: Decimal) -> Decimal:
    value = Decimal(units) * step
    exponent = step.as_tuple().exponent
    return value.quantize(step) if isinstance(exponent, int) and exponent <= 0 else value


def is_l2_row(row: Mapping[str, Any]) -> bool:
    return "px_step" in row and "bid_px_1" in row


def decode_l2_row(row: Mapping[str, Any]) -> tuple[tuple[Level, ...], tuple[Level, ...]]:
    """Inverse of the recorder's ``encode_l2`` for the level ladder: ``(bids, asks)``."""
    try:
        px_step, qty_step = Decimal(str(row["px_step"])), Decimal(str(row["qty_step"]))
    except (KeyError, ArithmeticError) as exc:
        raise CodecError(f"missing/invalid step columns: {exc}") from exc
    out: list[tuple[Level, ...]] = []
    for side, side_name in (("bid", "buy"), ("ask", "sell")):
        levels: list[Level] = []
        for i in range(1, L2_LEVELS + 1):
            px = row.get(f"{side}_px_{i}")
            if px is None:
                break
            qty = row.get(f"{side}_qty_{i}")
            if qty is None:
                raise CodecError(f"{side}_qty_{i} missing for a present price")
            cnt = row.get(f"{side}_cnt_{i}")
            levels.append(
                Level(from_units(int(px), px_step), from_units(int(qty), qty_step), int(cnt or 0))
            )
        out.append(sort_levels(levels, side_name))
    return out[0], out[1]


def decode_ladder(rows: Sequence[Any], side: str) -> tuple[Level, ...]:
    """``[[price, quantity, count], ...]`` (Redis ``book_payload``) -> levels, best first."""
    levels: list[Level] = []
    for row in rows:
        if isinstance(row, Mapping):
            price, qty, cnt = row.get("price"), row.get("quantity"), row.get("count", 1)
        elif isinstance(row, Sequence) and not isinstance(row, str | bytes) and len(row) >= 2:
            price, qty = row[0], row[1]
            cnt = row[2] if len(row) > 2 else 1
        else:
            raise CodecError(f"unrecognised level {row!r}")
        try:
            levels.append(Level(Decimal(str(price)), Decimal(str(qty)), int(cnt or 0)))
        except ArithmeticError as exc:
            raise CodecError(f"bad level {row!r}: {exc}") from exc
    return sort_levels(levels, side)
