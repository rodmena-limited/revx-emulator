"""The matching engine: order lifecycle, taker execution, reserved accounting, fills.

Resting limit orders are filled by the ACTIVE fill model as the feed moves (``advance``);
market and ``allow_taker`` crossings execute immediately against the displayed book at the
taker fee. ``post_only`` orders that would cross are rejected (ack ``state=rejected`` or HTTP
400, ``EngineConfig.post_only_reject_mode``).
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable, Iterable, Sequence
from decimal import Decimal
from typing import Any

from revx_emulator.config import EngineConfig
from revx_emulator.errors import (
    MSG_DUPLICATE_CLIENT_ID,
    MSG_INSUFFICIENT_FUNDS,
    MSG_ORDER_NOT_FOUND,
    MSG_ORDER_NOT_OPEN,
    MSG_POST_ONLY_CROSS,
)
from revx_emulator.faults import FaultState
from revx_emulator.feeds.base import Feed, FeedUpdate, Snapshot
from revx_emulator.fills.base import ModelFill, Resting
from revx_emulator.fills.runner import FillRunner
from revx_emulator.matching.execution import (
    OrderError,
    OrderSpec,
    parse_place,
    parse_replace,
    plan_taker,
    validate_limit,
)
from revx_emulator.matching.ledger import InsufficientFunds, Ledger
from revx_emulator.matching.orders import Fill, IdMinter, Order, OrderState
from revx_emulator.state import MarketState, encode_cursor

FEE_STEP = Decimal("0.00000001")


class MatchingEngine:
    def __init__(
        self,
        *,
        market: MarketState,
        ledger: Ledger,
        feed: Feed,
        runner: FillRunner,
        ids: IdMinter,
        config: EngineConfig,
        faults: FaultState,
        now_ms: Callable[[], int],
        on_feed: Callable[[str], None] | None = None,
    ) -> None:
        self.market, self.ledger, self.feed, self.runner = market, ledger, feed, runner
        self.ids, self.config, self.faults, self._now = ids, config, faults, now_ms
        self._on_feed = on_feed
        self._lock = asyncio.Lock()
        self.orders: dict[str, Order] = {}
        self.by_client_id: dict[str, str] = {}
        self.fills: list[Fill] = []
        self._fills_hash = hashlib.sha256()
        self.advances = 0
        self.placements = 0

    def reset(self) -> None:
        self.orders.clear()
        self.by_client_id.clear()
        self.fills.clear()
        self._fills_hash = hashlib.sha256()
        self.ledger.reset()
        self.runner.reset()
        self.ids.reset()
        self.placements = 0

    # -- feed -----------------------------------------------------------------------------
    async def advance(self, now_ms: int) -> dict[str, int]:
        """Pump the feed, apply books/prints, run the fill models, settle active fills."""
        async with self._lock:
            update = await self.feed.pump(now_ms)
            return self._apply_update(update, now_ms)

    async def push(self, update: FeedUpdate, now_ms: int) -> dict[str, int]:
        """Apply an operator-supplied update (``POST /_admin/feed``) like a feed pump."""
        async with self._lock:
            return self._apply_update(update, now_ms)

    def _apply_update(self, update: FeedUpdate, now_ms: int) -> dict[str, int]:
        moved = self.market.apply_update(update)
        self.advances += 1
        fills = 0
        for pair in moved:  # only the ACCOUNT ladder drives the fill models
            snapshot = self.market.snapshot(pair)
            if snapshot is not None:
                self._note("book")
                fills += self._apply(self.runner.on_book(pair, snapshot, now_ms))
        for pair, prints in update.prints.items():
            if prints and pair in self.market.pairs:
                self._note("prints")
                fills += self._apply(self.runner.on_prints(pair, prints))
        for pair in list(self.market.snapshots):
            fills += self._apply(self.runner.on_time(pair, self.market.snapshot(pair), now_ms))
        prints_n = sum(len(p) for p in update.prints.values())
        return {"books": len(update.books), "prints": prints_n, "fills": fills}

    def _note(self, kind: str) -> None:
        if self._on_feed is not None:
            self._on_feed(kind)

    def _apply(self, fills: Iterable[ModelFill]) -> int:
        n = 0
        for f in fills:
            order = self.orders.get(f.order_id)
            if order is None or not order.is_open:
                continue
            self._execute(order, f.price, f.quantity, f.ts, is_maker=True, model=self.runner.active)
            n += 1
        return n

    # -- fills ----------------------------------------------------------------------------
    def _fee(self, notional: Decimal, is_maker: bool) -> Decimal:
        bps = self.config.maker_fee_bps if is_maker else self.config.taker_fee_bps
        return (notional * bps / Decimal(10_000)).quantize(FEE_STEP)

    def _execute(
        self, order: Order, price: Decimal, qty: Decimal, ts: int, *, is_maker: bool, model: str
    ) -> Fill:
        qty = min(qty, order.leaves_quantity) if order.quantity is not None else qty
        notional = price * qty
        fee = self._fee(notional, is_maker)
        from_reserved = order.reserved > 0  # resting limits reserved; market orders did not
        self.ledger.settle(order.pair, order.side, price, qty, fee, from_reserved=from_reserved)
        if from_reserved:
            order.reserved -= min(order.reserved, notional if order.side == "buy" else qty)
        order.filled_quantity += qty
        order.filled_amount += notional
        order.total_fee += fee
        order.updated = ts
        fill = Fill(
            seq=len(self.fills) + 1,
            trade_id=self.ids.trade_id(),
            order_id=order.id,
            pair=order.pair,
            side=order.side,
            price=price,
            quantity=qty,
            is_maker=is_maker,
            fee=fee,
            ts=ts,
            model=model,
        )
        order.fills.append(fill)
        self.fills.append(fill)
        # Settlement digest: trade ids, fees and maker flags included (the fill-model hashes
        # cover only the model's own output lines).
        line = (
            f"{fill.seq}|{fill.trade_id}|{fill.order_id}|{fill.pair}|{fill.side}|{fill.price}|"
            f"{fill.quantity}|{fill.fee}|{int(fill.is_maker)}|{fill.ts}|{fill.model}\n"
        )
        self._fills_hash.update(line.encode())
        done = order.quantity is not None and order.leaves_quantity <= 0
        if done:
            order.status = OrderState.filled
            self._release(order)
            self.runner.on_cancel(order.id)
        elif order.status is OrderState.new:
            order.status = OrderState.partially_filled
        return fill

    def _release(self, order: Order) -> None:
        if order.reserved > 0:
            self.ledger.release(order.reserved_currency, order.reserved)
            order.reserved = Decimal(0)

    # -- placement ------------------------------------------------------------------------
    def _steps(self, pair: str) -> tuple[Decimal, Decimal, Decimal]:
        cfg = self.market.pairs[pair]
        return (
            Decimal(str(cfg.get("quote_step", "0.01"))),
            Decimal(str(cfg.get("base_step", "0.00000001"))),
            Decimal(str(cfg.get("min_order_size_quote", "0.1"))),
        )

    def _crosses(self, spec: OrderSpec, price: Decimal, snapshot: Snapshot | None) -> bool:
        if snapshot is None:
            return False
        if spec.side == "buy":
            return snapshot.best_ask is not None and snapshot.best_ask <= price
        return snapshot.best_bid is not None and snapshot.best_bid >= price

    def _new_order(
        self, spec: OrderSpec, now: int, price: Decimal | None, qty: Decimal | None
    ) -> Order:
        base, _, quote = spec.pair.partition("/")
        return Order(
            id=self.ids.order_id(),
            client_order_id=spec.client_order_id,
            pair=spec.pair,
            side=spec.side,
            type=spec.type,
            price=price,
            quantity=qty,
            amount=spec.amount,
            execution_instructions=spec.instructions,
            created=now,
            updated=now,
            fee_currency=quote,
            reserved_currency=quote if spec.side == "buy" else base,
        )

    def _check_duplicate(self, client_id: str) -> None:
        if client_id in self.by_client_id and self.config.duplicate_client_order_id == "reject":
            raise OrderError(409, MSG_DUPLICATE_CLIENT_ID)

    def _register(self, order: Order) -> Order:
        order.seq = len(self.orders) + 1
        self.orders[order.id] = order
        self.by_client_id[order.client_order_id] = order.id
        return order

    def place(self, body: Any, now: int) -> Order:
        spec = parse_place(body, self.market.pairs)
        self.placements += 1
        self._check_duplicate(spec.client_order_id)
        if spec.type == "market":
            return self._place_market(spec, now)
        return self._place_limit(spec, now, previous=None)

    def _place_limit(self, spec: OrderSpec, now: int, previous: str | None) -> Order:
        quote_step, base_step, min_notional = self._steps(spec.pair)
        price, qty = validate_limit(spec, quote_step, base_step, min_notional)
        snapshot = self.market.snapshot(spec.pair)
        crossing = self._crosses(spec, price, snapshot)
        if "post_only" in spec.instructions and self.faults.consume("post_only_race") is not None:
            crossing = True
        order = self._new_order(spec, now, price, qty)
        order.previous_order_id = previous
        if "post_only" in spec.instructions and crossing:
            if self.config.post_only_reject_mode == "http_400":
                raise OrderError(400, MSG_POST_ONLY_CROSS)
            order.status = OrderState.rejected
            return self._register(order)
        base, _, quote = spec.pair.partition("/")
        try:
            if spec.side == "buy":
                order.reserved = price * qty
                self.ledger.reserve(quote, order.reserved)
            else:
                order.reserved = qty
                self.ledger.reserve(base, order.reserved)
        except InsufficientFunds as exc:
            raise OrderError(400, MSG_INSUFFICIENT_FUNDS) from exc
        self._register(order)
        if crossing:
            for lvl_price, lvl_qty in plan_taker(
                snapshot,
                spec.side,
                base_qty=qty,
                quote_amount=None,
                limit_price=price,
                base_step=base_step,
            ):
                self._execute(order, lvl_price, lvl_qty, now, is_maker=False, model="taker")
                if not order.is_open:
                    break
        if order.is_open and order.leaves_quantity > 0:
            self.runner.on_place(
                Resting(order.id, order.pair, order.side, price, order.leaves_quantity, now),
                snapshot,
            )
        return order

    def _place_market(self, spec: OrderSpec, now: int) -> Order:
        _, base_step, _ = self._steps(spec.pair)
        base, _, quote = spec.pair.partition("/")
        plan = plan_taker(
            self.market.snapshot(spec.pair),
            spec.side,
            base_qty=spec.quantity,
            quote_amount=spec.amount,
            limit_price=None,
            base_step=base_step,
        )
        if not plan:
            raise OrderError(400, "No liquidity")
        total_base = sum((q for _, q in plan), Decimal(0))
        total_quote = sum((p * q for p, q in plan), Decimal(0))
        try:
            if spec.side == "buy":
                self.ledger.require(quote, total_quote + self._fee(total_quote, False))
            else:
                self.ledger.require(base, total_base)
        except InsufficientFunds as exc:
            raise OrderError(400, MSG_INSUFFICIENT_FUNDS) from exc
        order = self._new_order(spec, now, None, spec.quantity)
        self._register(order)
        for lvl_price, lvl_qty in plan:
            self._execute(order, lvl_price, lvl_qty, now, is_maker=False, model="taker")
        if order.is_open:  # ioc: whatever the book could not absorb is cancelled
            leftover = (spec.amount or Decimal(0)) - order.filled_amount
            dust = plan[-1][0] * base_step  # less than one base step at the last price
            done = spec.quantity is None and leftover < dust
            order.status = OrderState.filled if done else OrderState.cancelled
            self.runner.on_cancel(order.id)
        return order

    # -- mutations ------------------------------------------------------------------------
    def _open_order(self, order_id: str) -> Order:
        order = self.orders.get(order_id)
        if order is None:
            raise OrderError(404, MSG_ORDER_NOT_FOUND)
        if not order.is_open:
            raise OrderError(400, MSG_ORDER_NOT_OPEN)
        return order

    def replace(self, order_id: str, body: Any, now: int) -> Order:
        parent = self._open_order(order_id)
        spec = parse_replace(body, parent.pair, parent.side)
        self.placements += 1
        self._check_duplicate(spec.client_order_id)
        self._withdraw(parent, OrderState.replaced, now)
        try:
            child = self._place_limit(spec, now, previous=parent.id)
        except OrderError:
            self._restore(parent, now)
            raise
        if child.status is OrderState.rejected:
            self._restore(parent, now)
        return child

    def _withdraw(self, order: Order, state: OrderState, now: int) -> None:
        self._release(order)
        self.runner.on_cancel(order.id)
        order.status = state
        order.updated = now

    def _restore(self, order: Order, now: int) -> None:
        """A failed replace leaves the parent resting exactly as it was."""
        assert order.price is not None
        order.reserved = (
            order.price * order.leaves_quantity if order.side == "buy" else order.leaves_quantity
        )
        self.ledger.reserve(order.reserved_currency, order.reserved)
        order.status = OrderState.partially_filled if order.filled_quantity else OrderState.new
        order.updated = now
        self.runner.on_place(
            Resting(order.id, order.pair, order.side, order.price, order.leaves_quantity, now),
            self.market.snapshot(order.pair),
        )

    def cancel(self, order_id: str, now: int) -> Order:
        order = self._open_order(order_id)
        self._withdraw(order, OrderState.cancelled, now)
        return order

    def cancel_all(self, now: int, pair: str | None = None) -> list[Order]:
        out = []
        for order in list(self.orders.values()):
            if order.is_open and (pair is None or order.pair == pair):
                self._withdraw(order, OrderState.cancelled, now)
                out.append(order)
        return out

    # -- queries --------------------------------------------------------------------------
    def get(self, order_id: str) -> Order:
        order = self.orders.get(order_id)
        if order is None:
            raise OrderError(404, MSG_ORDER_NOT_FOUND)
        return order

    def active(
        self,
        *,
        pairs: Sequence[str] | None = None,
        states: Sequence[str] | None = None,
        types: Sequence[str] | None = None,
        side: str | None = None,
    ) -> list[Order]:
        wanted = set(states) if states else None
        return [
            o
            for o in self.orders.values()
            if (o.is_open if wanted is None else o.status.value in wanted)
            and (not pairs or o.pair in pairs)
            and (not types or o.type in types)
            and (side is None or o.side == side)
        ]

    def historical(
        self,
        *,
        states: Sequence[str] | None = None,
        pairs: Sequence[str] | None = None,
        start_ms: int | None = None,
        end_ms: int | None = None,
        cursor: tuple[int, str] | None = None,
        limit: int = 100,
    ) -> tuple[list[Order], str]:
        wanted = set(states) if states else None
        rows = [
            o
            for o in self.orders.values()
            if (not o.is_open if wanted is None else o.status.value in wanted)
            and (not pairs or o.pair in pairs)
            and (start_ms is None or o.updated >= start_ms)
            and (end_ms is None or o.updated < end_ms)
        ]
        rows.sort(key=lambda o: (o.updated, o.seq), reverse=True)
        return _page(rows, cursor, limit, key=lambda o: (o.updated, o.id))

    def fills_for(self, order_id: str) -> list[Fill]:
        return list(self.get(order_id).fills)

    def private_trades(
        self,
        pair: str,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        cursor: tuple[int, str] | None = None,
        limit: int = 100,
    ) -> tuple[list[Fill], str]:
        rows = [
            f
            for f in reversed(self.fills)
            if f.pair == pair
            and (start_ms is None or f.ts >= start_ms)
            and (end_ms is None or f.ts < end_ms)
        ]
        return _page(rows, cursor, limit, key=lambda f: (f.ts, f.trade_id))

    def state(self) -> dict[str, Any]:
        open_orders = [o for o in self.orders.values() if o.is_open]
        return {
            "orders": len(self.orders),
            "open": len(open_orders),
            "fills": len(self.fills),
            "fills_hash": self._fills_hash.hexdigest(),
            "placements": self.placements,
            "advances": self.advances,
            "config": self.config.to_wire(),
            "feed": self.feed.describe(),
            "balances": self.ledger.to_wire(),
            "fill_models": self.runner.state(),
        }


def _page[T](
    rows: list[T],
    cursor: tuple[int, str] | None,
    limit: int,
    key: Callable[[T], tuple[int, str]],
) -> tuple[list[T], str]:
    """Cursor pagination in the venue's style: ``next_cursor`` is ``""`` on the last page."""
    if cursor is not None:
        for i, row in enumerate(rows):
            if key(row) == cursor:
                rows = rows[i + 1 :]
                break
        else:
            rows = [r for r in rows if key(r)[0] < cursor[0]]
    page = rows[:limit]
    if len(rows) > limit and page:
        ts, ident = key(page[-1])
        return page, encode_cursor(ts, ident)
    return page, ""
