"""Venue rate limits as token buckets and window quotas (measured 2026-08-25, see README).

  order placement   10/s  AND 1,000/day   (day window: rolling | utc, ``LimitsConfig``)
  replace           10/s  (+ a placement token when ``replace_counts_as_placement``)
  cancel            100/s AND 1,000/min
  public endpoints  1/s PER ENDPOINT (UK/EEA books share one bucket; ``configuration/pairs``
                    and ``configuration/currencies`` are separate endpoints)
  auth market data  100/s AND 1,000/min; ``/1.0/trades/private`` costs 1 token PER REQUESTED
                    DAY of its window (measured), other market-data calls 1 token
A refused request is 429 with the recorded body and ``Retry-After`` in MILLISECONDS. All the
buckets run on the venue clock (``VenueClock``), so a frozen test clock makes them exact.
Order reads (``orders/*``) and ``balances`` are not metered (rule unmeasured).
"""

from __future__ import annotations

import math
import re
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs

from starlette.types import ASGIApp, Receive, Scope, Send

from revx_emulator.config import LimitsConfig
from revx_emulator.errors import rate_limit_response

DAY_MS = 86_400_000
MINUTE_MS = 60_000

_PUBLIC = re.compile(
    r"^/api/\d\.\d/public/(order-book|tickers|trades|candles|configuration/pairs|configuration/currencies)"
)
_MD_AUTH = re.compile(r"^/api/1\.0/(order-book/|trades/all/|trades/private/|tickers$|candles/)")
_PRIVATE_TRADES = "/api/1.0/trades/private/"
_ORDER = re.compile(r"^/api/1\.0/orders(?:/([^/]+))?$")


@dataclass(frozen=True)
class Decision:
    ok: bool
    retry_after_ms: int = 0
    bucket: str = ""


class TokenBucket:
    """Continuous refill; capacity = one second's worth of tokens (burst of ``rate``)."""

    def __init__(self, name: str, rate_per_s: int) -> None:
        self.name = name
        self.capacity = float(rate_per_s)
        self.refill_per_s = float(rate_per_s)
        self.tokens = self.capacity
        self._updated_ms: int | None = None
        self.refused = 0
        self.admitted = 0

    def _refill(self, now_ms: int) -> None:
        if self._updated_ms is None:
            self._updated_ms = now_ms
        elapsed = max(0, now_ms - self._updated_ms)
        self.tokens = min(self.capacity, self.tokens + elapsed / 1000.0 * self.refill_per_s)
        self._updated_ms = now_ms

    def peek(self, now_ms: int, cost: int = 1) -> int:
        """0 when ``cost`` tokens are available, else milliseconds until they are. A cost above
        the capacity waits for a full bucket (it can never be fully covered)."""
        self._refill(now_ms)
        need = min(float(cost), self.capacity)
        if self.tokens >= need:
            return 0
        return max(1, math.ceil((need - self.tokens) / self.refill_per_s * 1000.0))

    def take(self, now_ms: int, cost: int = 1) -> None:
        self._refill(now_ms)
        self.tokens -= float(cost)
        self.admitted += 1

    def state(self, now_ms: int) -> dict[str, Any]:
        self._refill(now_ms)
        return {
            "kind": "token_bucket",
            "rate_per_s": self.refill_per_s,
            "tokens": round(self.tokens, 3),
            "admitted": self.admitted,
            "refused": self.refused,
        }


class WindowQuota:
    """``limit`` events per window: ``rolling`` (sliding ``window_ms``) or ``utc`` (calendar
    day in UTC; only meaningful for the day quota)."""

    def __init__(self, name: str, limit: int, window_ms: int, mode: str = "rolling") -> None:
        self.name = name
        self.limit = limit
        self.window_ms = window_ms
        self.mode = mode
        self._events: deque[int] = deque()
        self._utc_day: int | None = None
        self._utc_count = 0
        self.refused = 0
        self.admitted = 0

    def _purge(self, now_ms: int) -> None:
        if self.mode == "utc":
            day = now_ms // DAY_MS
            if day != self._utc_day:
                self._utc_day, self._utc_count = day, 0
            return
        floor = now_ms - self.window_ms
        while self._events and self._events[0] <= floor:
            self._events.popleft()

    def used(self, now_ms: int) -> int:
        self._purge(now_ms)
        return self._utc_count if self.mode == "utc" else len(self._events)

    def peek(self, now_ms: int, cost: int = 1) -> int:
        used = self.used(now_ms)
        need = min(cost, self.limit)
        if used + need <= self.limit:
            return 0
        if self.mode == "utc":
            return max(1, (now_ms // DAY_MS + 1) * DAY_MS - now_ms)
        # wait until enough of the oldest events have left the window
        leaving = self._events[used + need - self.limit - 1]
        return max(1, leaving + self.window_ms - now_ms)

    def take(self, now_ms: int, cost: int = 1) -> None:
        self._purge(now_ms)
        if self.mode == "utc":
            self._utc_count += cost
        else:
            self._events.extend([now_ms] * cost)
        self.admitted += 1

    def state(self, now_ms: int) -> dict[str, Any]:
        return {
            "kind": "window_quota",
            "mode": self.mode,
            "limit": self.limit,
            "window_ms": self.window_ms,
            "used": self.used(now_ms),
            "admitted": self.admitted,
            "refused": self.refused,
        }


Bucket = TokenBucket | WindowQuota


def classify(method: str, path: str) -> str | None:
    """Which limit a request falls under, or None (balances, order reads, admin, health)."""
    m = _PUBLIC.match(path)
    if m:
        return f"public:{m.group(1)}"
    if _MD_AUTH.match(path):
        return "md_auth"
    m = _ORDER.match(path)
    if m:
        order_id = m.group(1)
        if method == "POST" and order_id is None:
            return "place"
        if method == "PUT" and order_id is not None:
            return "replace"
        if method == "DELETE":
            return "cancel"
    return None


def request_cost(path: str, query: bytes | str, now_ms: int) -> int:
    """Tokens a request spends: 1, except ``/1.0/trades/private`` which costs one per requested
    day (measured): ``ceil((end_date - start_date) / 1 day)``, ``end_date`` defaulting to now;
    no ``start_date`` -> 1."""
    if not path.startswith(_PRIVATE_TRADES):
        return 1
    text = query.decode("latin-1") if isinstance(query, bytes) else query
    params = parse_qs(text)
    try:
        start = int(params["start_date"][0])
        end = int(params["end_date"][0]) if "end_date" in params else now_ms
    except (KeyError, ValueError, IndexError):
        return 1
    return max(1, math.ceil((end - start) / DAY_MS))


class RateLimiter:
    def __init__(self, config: LimitsConfig) -> None:
        self.config = config
        self.reset()

    def reset(self) -> None:
        c = self.config
        self.place_s = TokenBucket("place_per_s", c.place_per_s)
        self.place_day = WindowQuota("place_per_day", c.place_per_day, DAY_MS, c.day_window)
        self.replace_s = TokenBucket("replace_per_s", c.replace_per_s)
        self.cancel_s = TokenBucket("cancel_per_s", c.cancel_per_s)
        self.cancel_min = WindowQuota("cancel_per_min", c.cancel_per_min, MINUTE_MS)
        self.md_auth_s = TokenBucket("md_auth_per_s", c.md_auth_per_s)
        self.md_auth_min = WindowQuota("md_auth_per_min", c.md_auth_per_min, MINUTE_MS)
        self.public: dict[str, TokenBucket] = {}
        self.refusals = 0

    def _buckets(self, kind: str) -> list[Bucket]:
        if kind == "place":
            return [self.place_s, self.place_day]
        if kind == "replace":
            extra: list[Bucket] = (
                [self.place_s, self.place_day] if self.config.replace_counts_as_placement else []
            )
            return [self.replace_s, *extra]
        if kind == "cancel":
            return [self.cancel_s, self.cancel_min]
        if kind == "md_auth":
            return [self.md_auth_s, self.md_auth_min]
        endpoint = kind.partition(":")[2]
        bucket = self.public.get(endpoint)
        if bucket is None:
            bucket = self.public[endpoint] = TokenBucket(
                f"public:{endpoint}", self.config.public_per_s
            )
        return [bucket]

    def admit(self, kind: str, now_ms: int, cost: int = 1) -> Decision:
        """Check every bucket the request touches; consume from all only when all admit."""
        if not self.config.enabled:
            return Decision(True)
        buckets = self._buckets(kind)
        worst: tuple[int, str] = (0, "")
        for bucket in buckets:
            wait = bucket.peek(now_ms, cost)
            if wait > worst[0]:
                worst = (wait, bucket.name)
        if worst[0] > 0:
            for bucket in buckets:
                if bucket.name == worst[1]:
                    bucket.refused += 1
            self.refusals += 1
            return Decision(False, worst[0], worst[1])
        for bucket in buckets:
            bucket.take(now_ms, cost)
        return Decision(True)

    def all_buckets(self) -> list[Bucket]:
        return [
            self.place_s,
            self.place_day,
            self.replace_s,
            self.cancel_s,
            self.cancel_min,
            self.md_auth_s,
            self.md_auth_min,
            *self.public.values(),
        ]

    def state(self, now_ms: int) -> dict[str, Any]:
        return {
            "enabled": self.config.enabled,
            "day_window": self.config.day_window,
            "replace_counts_as_placement": self.config.replace_counts_as_placement,
            "refusals": self.refusals,
            "buckets": {b.name: b.state(now_ms) for b in self.all_buckets()},
        }


class RateLimitMiddleware:
    """Pure ASGI: sits INSIDE the signature middleware so only authenticated (or public)
    requests spend tokens, the way the venue meters per key."""

    def __init__(
        self,
        app: ASGIApp,
        limiter: RateLimiter,
        now_ms: Callable[[], int],
        on_refused: Callable[[str], None] | None = None,
    ) -> None:
        self._app = app
        self._limiter = limiter
        self._now = now_ms
        self._on_refused = on_refused

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            kind = classify(scope["method"], scope["path"])
            if kind is not None:
                now = self._now()
                cost = request_cost(scope["path"], scope.get("query_string", b""), now)
                decision = self._limiter.admit(kind, now, cost)
                if not decision.ok:
                    if self._on_refused is not None:
                        self._on_refused(decision.bucket)
                    response = rate_limit_response(self._now(), decision.retry_after_ms)
                    await response(scope, receive, send)
                    return
        await self._app(scope, receive, send)
