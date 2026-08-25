"""The measured rates at their REAL sizes (``LimitsConfig()`` defaults), exercised on the
``RateLimiter`` with a frozen clock: every rule blocks at N+1 and admits again exactly when the
window/refill says so (both directions), with the Retry-After values a client would see."""

from __future__ import annotations

import pytest

from revx_emulator.config import LimitsConfig
from revx_emulator.limits import DAY_MS, MINUTE_MS, RateLimiter


def _burst(limiter: RateLimiter, kind: str, n: int, start_ms: int, per_s: int) -> int:
    """``n`` admitted calls at ``per_s`` per second from ``start_ms``; returns the last time."""
    t = start_ms
    for i in range(n):
        t = start_ms + i * (1000 // per_s)
        assert limiter.admit(kind, t).ok, (kind, i, t)
    return t


@pytest.mark.parametrize(("kind", "per_s"), [("cancel", 100), ("md_auth", 100)])
def test_per_second_then_per_minute_quota_at_defaults(kind: str, per_s: int) -> None:
    limiter = RateLimiter(LimitsConfig())
    for _ in range(per_s):
        assert limiter.admit(kind, 0).ok
    refused = limiter.admit(kind, 0)
    assert (refused.ok, refused.retry_after_ms, refused.bucket) == (False, 10, f"{kind}_per_s")
    assert limiter.admit(kind, 10).ok, "one token refilled after 10 ms"
    limiter.reset()
    last = _burst(limiter, kind, 1_000, 0, per_s)  # 1,000 over 10 s
    assert last == 9_990
    refused = limiter.admit(kind, 10_500)
    assert refused.bucket == f"{kind}_per_min" and refused.retry_after_ms == MINUTE_MS - 10_500
    assert limiter.admit(kind, 59_999).retry_after_ms == 1
    assert limiter.admit(kind, 60_000).ok, "the first event left the 60 s window"
    assert not limiter.admit(kind, 60_005).ok, "the second event leaves at 60_010"
    assert limiter.admit(kind, 60_010).ok


@pytest.mark.parametrize("day_window", ["rolling", "utc"])
def test_placement_day_quota_at_defaults(day_window: str) -> None:
    limiter = RateLimiter(LimitsConfig(day_window=day_window))
    t0 = 5 * DAY_MS + 3_600_000  # 01:00 UTC on some day
    for _ in range(10):
        assert limiter.admit("place", t0).ok
    refused = limiter.admit("place", t0)
    assert (refused.bucket, refused.retry_after_ms) == ("place_per_s", 100)
    limiter.reset()
    last = _burst(limiter, "place", 1_000, t0, 10)  # 1,000 over 100 s
    assert last == t0 + 99_900
    refused = limiter.admit("place", t0 + 100_500)
    assert refused.bucket == "place_per_day"
    if day_window == "rolling":
        assert refused.retry_after_ms == DAY_MS - 100_500 == 86_299_500
        assert not limiter.admit("place", t0 + DAY_MS - 1).ok
        assert limiter.admit("place", t0 + DAY_MS).ok
    else:
        midnight = (t0 // DAY_MS + 1) * DAY_MS
        assert refused.retry_after_ms == midnight - (t0 + 100_500)
        assert not limiter.admit("place", midnight - 1).ok
        assert limiter.admit("place", midnight).ok


def test_replace_at_defaults_spends_a_placement_too() -> None:
    limiter = RateLimiter(LimitsConfig())
    for _ in range(10):
        assert limiter.admit("replace", 0).ok
    refused = limiter.admit("replace", 0)
    assert (refused.bucket, refused.retry_after_ms) == ("replace_per_s", 100)
    place = limiter.admit("place", 0)
    assert (place.bucket, place.retry_after_ms) == ("place_per_s", 100), "10 replaces drained it"
    assert limiter.admit("replace", 100).ok and limiter.admit("place", 200).ok
    off = RateLimiter(LimitsConfig(replace_counts_as_placement=False))
    for _ in range(10):
        assert off.admit("replace", 0).ok
    assert off.admit("place", 0).ok, "the switch off: placements untouched"
    assert off.state(0)["buckets"]["place_per_day"]["used"] == 1


def test_public_endpoint_at_defaults() -> None:
    limiter = RateLimiter(LimitsConfig())
    assert limiter.admit("public:order-book", 0).ok
    refused = limiter.admit("public:order-book", 0)
    assert (refused.bucket, refused.retry_after_ms) == ("public:order-book", 1000)
    assert limiter.admit("public:tickers", 0).ok, "another endpoint"
    assert not limiter.admit("public:order-book", 999).ok
    assert limiter.admit("public:order-book", 1000).ok
