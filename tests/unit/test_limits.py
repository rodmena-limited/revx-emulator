"""Rate limits: every bucket refuses when exceeded AND admits again when it should
(both directions), 429 carries the recorded body and Retry-After in milliseconds."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from revx_client.errors import error_from_response

from revx_emulator.app import create_app
from revx_emulator.config import EmulatorConfig, LimitsConfig
from revx_emulator.limits import (
    DAY_MS,
    RateLimiter,
    TokenBucket,
    WindowQuota,
    classify,
    request_cost,
)
from tests.conftest import Clock
from tests.unit.helpers import Api, ack_of

BOOK = "/api/2.0/public/order-book/BTC-USD"


def _limits(**overrides: object) -> LimitsConfig:
    return LimitsConfig(**{"enabled": True, "cancel_per_s": 3, "md_auth_per_s": 2, **overrides})  # type: ignore[arg-type]


@pytest.fixture
def limited(
    config: EmulatorConfig, private_key: Ed25519PrivateKey, clock: Clock
) -> Iterator[tuple[TestClient, Api]]:
    cfg = EmulatorConfig(**{**config.__dict__, "limits": _limits()})
    with TestClient(create_app(cfg)) as c:
        yield c, Api(c, private_key, clock)


def _assert_429(resp: object, retry_ms: int) -> None:
    assert getattr(resp, "status_code", None) == 429
    body = resp.json()  # type: ignore[attr-defined]
    assert list(body) == ["message", "error_id", "timestamp"]
    assert body["message"] == "Rate limit exceeded"
    headers = resp.headers  # type: ignore[attr-defined]
    assert headers["retry-after"] == str(retry_ms), "milliseconds, not seconds"
    err = error_from_response(429, body, headers, method="GET", path="/x")  # revx-client
    assert err.retry_after_ms == retry_ms  # type: ignore[attr-defined]
    assert str(err).startswith("Rate limit exceeded | status=429 | GET /x | error_id=")


def test_public_one_per_second_per_endpoint_books_share_regions(
    limited: tuple[TestClient, Api], clock: Clock
) -> None:
    c, _ = limited
    assert c.get(BOOK, params={"region": "UK"}).status_code == 200
    _assert_429(c.get(BOOK, params={"region": "EEA"}), 1000)
    assert c.get("/api/1.0/public/tickers").status_code == 200, "another endpoint, its own bucket"
    assert c.get("/api/2.0/public/order-book/ETH-USD").status_code == 429, "same endpoint"
    clock.now_ms += 999
    assert c.get(BOOK).status_code == 429
    clock.now_ms += 1
    assert c.get(BOOK).status_code == 200, "refilled after one second"
    state = c.get("/_admin/state").json()["limits"]
    assert state["enabled"] and state["buckets"]["public:order-book"]["refused"] == 3
    assert state["refusals"] == 3


def test_placement_ten_per_second_and_day_quota_rolling(
    config: EmulatorConfig, private_key: Ed25519PrivateKey, clock: Clock
) -> None:
    cfg = EmulatorConfig(**{**config.__dict__, "limits": _limits(place_per_day=12)})
    with TestClient(create_app(cfg)) as c:
        api = Api(c, private_key, clock)
        for i in range(10):
            ack_of(api.limit(f"p-{i}", "buy", "79000.00", "0.0001"))
        _assert_429(api.limit("p-10", "buy", "79000.00", "0.0001"), 100)
        clock.now_ms += 100
        ack_of(api.limit("p-10", "buy", "79000.00", "0.0001"))
        clock.now_ms += 100
        ack_of(api.limit("p-11", "buy", "79000.00", "0.0001"))  # 12th of the day
        clock.now_ms += 100
        resp = api.limit("p-12", "buy", "79000.00", "0.0001")
        _assert_429(resp, DAY_MS - 300)  # until the first placement leaves the rolling window
        assert c.get("/_admin/state").json()["limits"]["buckets"]["place_per_day"]["used"] == 12
        assert api.market("mk", "buy", base_size="0.0001").status_code == 429, "market counts"
        clock.now_ms += DAY_MS - 300
        ack_of(api.limit("p-12", "buy", "79000.00", "0.0001")), "the window rolled"


def test_day_quota_utc_resets_at_midnight(
    config: EmulatorConfig, private_key: Ed25519PrivateKey, clock: Clock
) -> None:
    limits = _limits(place_per_day=2, day_window="utc")
    cfg = EmulatorConfig(**{**config.__dict__, "limits": limits})
    with TestClient(create_app(cfg)) as c:
        api = Api(c, private_key, clock)
        ack_of(api.limit("u-1", "buy", "79000.00", "0.0001"))
        clock.now_ms += 200
        ack_of(api.limit("u-2", "buy", "79000.00", "0.0001"))
        clock.now_ms += 200
        midnight = (clock.now_ms // DAY_MS + 1) * DAY_MS
        _assert_429(api.limit("u-3", "buy", "79000.00", "0.0001"), midnight - clock.now_ms)
        clock.now_ms = midnight - 1
        assert api.limit("u-3", "buy", "79000.00", "0.0001").status_code == 429
        clock.now_ms = midnight
        ack_of(api.limit("u-3", "buy", "79000.00", "0.0001"))
        assert c.get("/_admin/state").json()["limits"]["day_window"] == "utc"


@pytest.mark.parametrize("counts", [True, False])
def test_replace_counts_as_placement_switch(
    config: EmulatorConfig, private_key: Ed25519PrivateKey, clock: Clock, counts: bool
) -> None:
    limits = _limits(place_per_day=2, replace_counts_as_placement=counts)
    cfg = EmulatorConfig(**{**config.__dict__, "limits": limits})
    with TestClient(create_app(cfg)) as c:
        api = Api(c, private_key, clock)
        parent = ack_of(api.limit("r-1", "buy", "79000.00", "0.0001"))["venue_order_id"]
        clock.now_ms += 200
        body = {"client_order_id": "r-2", "base_size": "0.0001", "price": "79001.00"}
        ack_of(api.put(f"/api/1.0/orders/{parent}", body))
        clock.now_ms += 200
        resp = api.limit("r-3", "buy", "79000.00", "0.0001")
        state = c.get("/_admin/state").json()["limits"]
        assert state["replace_counts_as_placement"] is counts
        if counts:
            assert resp.status_code == 429, "the PUT spent the second placement of the day"
            assert state["buckets"]["place_per_day"]["used"] == 2
        else:
            ack_of(resp)
            assert state["buckets"]["replace_per_s"]["admitted"] == 1
            assert state["buckets"]["place_per_day"]["used"] == 2


def test_cancel_and_auth_market_data_buckets(limited: tuple[TestClient, Api], clock: Clock) -> None:
    c, api = limited
    for _ in range(3):
        assert api.delete("/api/1.0/orders/nope").status_code == 404, "counted even when 404"
    _assert_429(api.delete("/api/1.0/orders/nope"), 334)
    _assert_429(api.delete("/api/1.0/orders"), 334)
    clock.now_ms += 334
    assert api.delete("/api/1.0/orders").status_code == 200
    assert api.get("/api/1.0/order-book/BTC-USD").status_code == 200
    assert api.get("/api/1.0/tickers").status_code == 200
    _assert_429(api.get("/api/1.0/trades/all/BTC-USD"), 500)
    assert api.get("/api/1.0/balances").status_code == 200, "balances are not metered"
    assert api.get("/api/1.0/orders/active").status_code == 200, "order reads are not metered"
    clock.now_ms += 500
    assert api.get("/api/1.0/candles/BTC-USD").status_code == 200
    metrics = c.get("/metrics").text
    assert 'revx_emulator_rate_limited_total{bucket="cancel_per_s"} 2.0' in metrics
    assert 'revx_emulator_rate_limited_total{bucket="md_auth_per_s"} 1.0' in metrics


def test_configuration_endpoints_are_separate_public_buckets(
    limited: tuple[TestClient, Api], clock: Clock
) -> None:
    c, _ = limited
    assert c.get("/api/1.0/public/configuration/pairs").status_code == 200
    assert c.get("/api/1.0/public/configuration/currencies").status_code == 200, (
        "a different endpoint: its own 1/s bucket (assumed; only the UK/EEA sharing is measured)"
    )
    _assert_429(c.get("/api/1.0/public/configuration/pairs"), 1000)
    _assert_429(c.get("/api/1.0/public/configuration/currencies"), 1000)
    clock.now_ms += 1000
    assert c.get("/api/1.0/public/configuration/pairs").status_code == 200
    buckets = c.get("/_admin/state").json()["limits"]["buckets"]
    assert buckets["public:configuration/pairs"]["refused"] == 1
    assert buckets["public:configuration/currencies"]["refused"] == 1


def test_private_trades_cost_one_token_per_requested_day(
    config: EmulatorConfig, private_key: Ed25519PrivateKey, clock: Clock
) -> None:
    """Measured: /1.0/trades/private spends one auth-market-data token per requested day."""
    cfg = EmulatorConfig(**{**config.__dict__, "limits": _limits(md_auth_per_s=10)})
    with TestClient(create_app(cfg)) as c:
        api = Api(c, private_key, clock)
        start = clock.now_ms - 3 * DAY_MS
        resp = api.get(
            "/api/1.0/trades/private/BTC-USD", f"start_date={start}&end_date={clock.now_ms}"
        )
        assert resp.status_code == 200
        tokens = c.get("/_admin/state").json()["limits"]["buckets"]["md_auth_per_s"]["tokens"]
        assert tokens == 7.0, "3 days -> 3 tokens spent out of 10"
        for _ in range(7):
            assert api.get("/api/1.0/trades/private/BTC-USD").status_code == 200, "1 token each"
        _assert_429(api.get("/api/1.0/trades/private/BTC-USD"), 100)
        _assert_429(api.get("/api/1.0/order-book/BTC-USD"), 100)  # same bucket as the book
        clock.now_ms += 100
        assert api.get("/api/1.0/trades/private/BTC-USD").status_code == 200
        clock.now_ms += 1_000  # full again: a 12-day window exceeds the capacity of 10
        start = clock.now_ms - 12 * DAY_MS
        assert api.get("/api/1.0/trades/private/BTC-USD", f"start_date={start}").status_code == 200
        # 12 tokens left the 10-token bucket: -2, so one more token is 300 ms away
        _assert_429(api.get("/api/1.0/trades/private/BTC-USD"), 300)


def test_minute_quotas_refuse_and_resume_over_http(
    config: EmulatorConfig, private_key: Ed25519PrivateKey, clock: Clock
) -> None:
    """cancel 1,000/min and auth market data 1,000/min, scaled to 3/min: the 4th call inside
    the minute is refused with Retry-After = ms until the first event leaves the window, and
    admitted again exactly when it does (both directions)."""
    limits = _limits(cancel_per_s=100, cancel_per_min=3, md_auth_per_s=100, md_auth_per_min=3)
    cfg = EmulatorConfig(**{**config.__dict__, "limits": limits})
    with TestClient(create_app(cfg)) as c:
        api = Api(c, private_key, clock)
        t0 = clock.now_ms
        for _ in range(3):
            assert api.delete("/api/1.0/orders").status_code == 200
            assert api.get("/api/1.0/tickers").status_code == 200
            clock.now_ms += 100
        _assert_429(api.delete("/api/1.0/orders"), 60_000 - 300)
        _assert_429(api.get("/api/1.0/candles/BTC-USD"), 60_000 - 300)
        buckets = c.get("/_admin/state").json()["limits"]["buckets"]
        assert buckets["cancel_per_min"]["used"] == 3 and buckets["cancel_per_min"]["refused"] == 1
        assert buckets["md_auth_per_min"]["used"] == 3 and buckets["md_auth_per_s"]["refused"] == 0
        clock.now_ms = t0 + 59_999
        _assert_429(api.delete("/api/1.0/orders"), 1)
        _assert_429(api.get("/api/1.0/tickers"), 1)
        clock.now_ms = t0 + 60_000
        assert api.delete("/api/1.0/orders").status_code == 200, "the first event left the window"
        assert api.get("/api/1.0/tickers").status_code == 200


def test_replace_bucket_refuses_and_resumes(
    config: EmulatorConfig, private_key: Ed25519PrivateKey, clock: Clock
) -> None:
    limits = _limits(replace_per_s=2, replace_counts_as_placement=False)
    cfg = EmulatorConfig(**{**config.__dict__, "limits": limits})
    with TestClient(create_app(cfg)) as c:
        api = Api(c, private_key, clock)
        current = ack_of(api.limit("rp-0", "buy", "79000.00", "0.0001"))["venue_order_id"]
        for i in (1, 2):
            body = {"client_order_id": f"rp-{i}", "base_size": "0.0001", "price": f"7900{i}.00"}
            current = ack_of(api.put(f"/api/1.0/orders/{current}", body))["venue_order_id"]
        body = {"client_order_id": "rp-3", "base_size": "0.0001", "price": "79003.00"}
        _assert_429(api.put(f"/api/1.0/orders/{current}", body), 500)
        buckets = c.get("/_admin/state").json()["limits"]["buckets"]
        assert (
            buckets["replace_per_s"]["refused"] == 1 and buckets["replace_per_s"]["admitted"] == 2
        )
        assert buckets["place_per_s"]["admitted"] == 1, "PUTs did not spend placements"
        assert api.order(current)["status"] == "new", "the refused PUT touched nothing"
        clock.now_ms += 500
        ack_of(api.put(f"/api/1.0/orders/{current}", body))


def test_unauthenticated_requests_do_not_spend_tokens(limited: tuple[TestClient, Api]) -> None:
    c, api = limited
    for _ in range(5):
        assert c.post("/api/1.0/orders", json={}).status_code == 401
    for i in range(10):
        ack_of(api.limit(f"n-{i}", "buy", "79000.00", "0.0001"))


def test_limits_off_switch(client: TestClient) -> None:
    for _ in range(5):
        assert client.get(BOOK).status_code == 200
    assert client.get("/_admin/state").json()["limits"]["enabled"] is False


def test_bucket_arithmetic_and_classification() -> None:
    b = TokenBucket("t", 10)
    assert b.peek(0) == 0
    for _ in range(10):
        b.take(0)
    assert b.peek(0) == 100 and b.peek(50) == 50 and b.peek(100) == 0
    q = WindowQuota("q", 2, 1000)
    q.take(0)
    q.take(10)
    assert q.peek(500) == 500 and q.peek(1000) == 0 and q.used(1000) == 1
    utc = WindowQuota("d", 1, DAY_MS, "utc")
    utc.take(DAY_MS + 5)
    assert utc.peek(DAY_MS + 6) == DAY_MS - 6 and utc.peek(2 * DAY_MS) == 0
    assert classify("POST", "/api/1.0/orders") == "place"
    assert classify("PUT", "/api/1.0/orders/abc") == "replace"
    assert (
        classify("DELETE", "/api/1.0/orders") == classify("DELETE", "/api/1.0/orders/x") == "cancel"
    )
    assert classify("GET", "/api/1.0/orders/active") is None
    assert classify("GET", "/api/2.0/public/order-book/BTC-USD") == "public:order-book"
    assert classify("GET", "/api/1.0/public/configuration/pairs") == "public:configuration/pairs"
    assert classify("GET", "/api/1.0/public/configuration/currencies") == (
        "public:configuration/currencies"
    )
    assert classify("GET", "/api/1.0/trades/private/BTC-USD") == "md_auth"
    assert request_cost("/api/1.0/order-book/BTC-USD", b"start_date=0&end_date=999999999", 5) == 1
    assert request_cost("/api/1.0/trades/private/BTC-USD", b"", 5) == 1
    assert request_cost("/api/1.0/trades/private/BTC-USD", b"start_date=0&end_date=1", 5) == 1
    two_days = f"start_date=0&end_date={DAY_MS + 1}".encode()
    assert request_cost("/api/1.0/trades/private/BTC-USD", two_days, 5) == 2
    assert request_cost("/api/1.0/trades/private/BTC-USD", b"start_date=0", 3 * DAY_MS) == 3
    assert request_cost("/api/1.0/trades/private/BTC-USD", b"start_date=x", 5) == 1
    assert classify("GET", "/api/1.0/order-book/BTC-USD") == "md_auth"
    assert classify("GET", "/api/1.0/tickers") == "md_auth"
    assert classify("GET", "/api/1.0/balances") is None
    limiter = RateLimiter(LimitsConfig(enabled=False))
    assert limiter.admit("place", 0).ok
    with pytest.raises(ValueError, match="day_window"):
        LimitsConfig(day_window="weekly")
