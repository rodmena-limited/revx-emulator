"""Signed-request helper shared by the order/fault/limit suites."""

from __future__ import annotations

import json
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from httpx import Response

from tests.conftest import API_KEY, Clock, sign_literal


class Api:
    """Sign every call literally (the venue's documented message) and send it."""

    def __init__(
        self, client: TestClient, key: Ed25519PrivateKey, clock: Clock, api_key: str = API_KEY
    ) -> None:
        self.client, self.key, self.clock, self.api_key = client, key, clock, api_key

    def call(self, method: str, path: str, query: str = "", body: Any | None = None) -> Response:
        raw = b"" if body is None else json.dumps(body, separators=(",", ":")).encode()
        headers = sign_literal(
            self.key, self.clock.now_ms, method, path, query, raw, api_key=self.api_key
        )
        if raw:
            headers["content-type"] = "application/json"
        url = f"{path}?{query}" if query else path
        resp: Response = self.client.request(method, url, content=raw or None, headers=headers)
        return resp

    def get(self, path: str, query: str = "") -> Response:
        return self.call("GET", path, query)

    def post(self, path: str, body: Any) -> Response:
        return self.call("POST", path, body=body)

    def put(self, path: str, body: Any) -> Response:
        return self.call("PUT", path, body=body)

    def delete(self, path: str, query: str = "") -> Response:
        return self.call("DELETE", path, query)

    # -- order helpers ----------------------------------------------------------------
    def limit(
        self,
        client_id: str,
        side: str,
        price: str,
        base_size: str,
        *,
        symbol: str = "BTC-USD",
        instructions: list[str] | None = None,
        quote_size: str | None = None,
    ) -> Response:
        size = {"quote_size": quote_size} if quote_size else {"base_size": base_size}
        return self.post(
            "/api/1.0/orders",
            {
                "client_order_id": client_id,
                "symbol": symbol,
                "side": side,
                "order_configuration": {
                    "limit": {
                        **size,
                        "price": price,
                        "execution_instructions": ["post_only"]
                        if instructions is None
                        else instructions,
                    }
                },
            },
        )

    def market(
        self,
        client_id: str,
        side: str,
        *,
        base_size: str | None = None,
        quote_size: str | None = None,
        symbol: str = "BTC-USD",
    ) -> Response:
        size = {"base_size": base_size} if base_size else {"quote_size": quote_size}
        return self.post(
            "/api/1.0/orders",
            {
                "client_order_id": client_id,
                "symbol": symbol,
                "side": side,
                "order_configuration": {"market": size},
            },
        )

    def balances(self) -> dict[str, dict[str, str]]:
        rows = self.get("/api/1.0/balances").json()
        return {row["currency"]: row for row in rows}

    def order(self, order_id: str) -> dict[str, Any]:
        resp = self.get(f"/api/1.0/orders/{order_id}")
        assert resp.status_code == 200, resp.text
        data: dict[str, Any] = resp.json()["data"]
        return data


def ack_of(resp: Response) -> dict[str, Any]:
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert list(body) == ["data", "metadata"] and len(body["data"]) == 1
    ack: dict[str, Any] = body["data"][0]
    assert list(ack) == ["venue_order_id", "client_order_id", "state"]
    return ack
