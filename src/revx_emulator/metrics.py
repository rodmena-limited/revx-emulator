"""Prometheus metrics on ``/metrics`` (GET and HEAD, same status and headers).

Per-app ``CollectorRegistry`` so several emulators (tests) never collide. Route labels are
path templates (ids and symbols collapsed) so cardinality stays bounded.
"""

from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, Request
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    generate_latest,
)
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_ROUTE_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^/api/1\.0/orders/fills/[^/]+$"), "/api/1.0/orders/fills/{id}"),
    (re.compile(r"^/api/1\.0/orders/(active|historical)$"), r"/api/1.0/orders/\1"),
    (re.compile(r"^/api/1\.0/orders/[^/]+$"), "/api/1.0/orders/{id}"),
    (re.compile(r"^/api/1\.0/trades/(all|private)/[^/]+$"), r"/api/1.0/trades/\1/{symbol}"),
    (re.compile(r"^/api/1\.0/(order-book|candles)/[^/]+$"), r"/api/1.0/\1/{symbol}"),
    (re.compile(r"^/api/2\.0/public/order-book/[^/]+$"), "/api/2.0/public/order-book/{symbol}"),
    (re.compile(r"^/api/1\.0/public/candles/[^/]+$"), "/api/1.0/public/candles/{symbol}"),
    (re.compile(r"^/_admin/faults/[^/]+$"), "/_admin/faults/{name}"),
)


def route_label(path: str) -> str:
    for pattern, label in _ROUTE_RULES:
        if pattern.match(path):
            return pattern.sub(label, path)
    return (
        path
        if path.startswith(("/api/", "/_admin", "/healthz", "/readyz", "/metrics"))
        else "other"
    )


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.requests = Counter(
            "revx_emulator_requests_total",
            "HTTP requests by route template, method and status",
            ["route", "method", "status"],
            registry=self.registry,
        )
        self.fills = Counter(
            "revx_emulator_fills_total",
            "Fills produced per fill model (active and shadow)",
            ["model"],
            registry=self.registry,
        )
        self.rate_limited = Counter(
            "revx_emulator_rate_limited_total",
            "Requests refused with 429 per bucket",
            ["bucket"],
            registry=self.registry,
        )
        self.bucket_tokens = Gauge(
            "revx_emulator_bucket_tokens",
            "Tokens available (token buckets) or remaining quota (window quotas)",
            ["bucket"],
            registry=self.registry,
        )
        self.orders_open = Gauge(
            "revx_emulator_orders_open",
            "Open orders in the matching engine",
            registry=self.registry,
        )
        self.faults_active = Gauge(
            "revx_emulator_faults_active", "1 while the fault is switched on", ["fault"],
            registry=self.registry,
        )  # fmt: skip
        self.feed_updates = Counter(
            "revx_emulator_feed_updates_total",
            "Book snapshots and print batches applied from the feed",
            ["kind"],
            registry=self.registry,
        )

        for model in ("trade_through", "queue", "intensity"):
            self.fills.labels(model)
        for kind in ("book", "prints"):
            self.feed_updates.labels(kind)

    def observe_request(self, path: str, method: str, status: int) -> None:
        self.requests.labels(route_label(path), method, str(status)).inc()

    def render(self) -> bytes:
        return bytes(generate_latest(self.registry))


class MetricsMiddleware:
    """Outermost: counts every response, including 401/429 and dropped connections (as 0)."""

    def __init__(self, app: ASGIApp, metrics: Metrics) -> None:
        self._app = app
        self._metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        status = 0

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
            await send(message)

        try:
            await self._app(scope, receive, send_wrapper)
        finally:
            self._metrics.observe_request(scope["path"], scope["method"], status)


router = APIRouter()


async def metrics_endpoint(request: Request) -> Response:
    metrics: Metrics = request.app.state.metrics
    refresh: Any = getattr(request.app.state, "refresh_metrics", None)
    if callable(refresh):
        refresh()
    body = metrics.render()
    headers = {"cache-control": "no-store"}
    if request.method == "HEAD":
        resp = Response(content=b"", media_type=CONTENT_TYPE_LATEST, headers=headers)
        resp.headers["content-length"] = str(len(body))
        return resp
    return Response(content=body, media_type=CONTENT_TYPE_LATEST, headers=headers)


router.add_api_route("/metrics", metrics_endpoint, methods=["GET", "HEAD"], name="metrics")
