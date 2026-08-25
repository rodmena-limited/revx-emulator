"""The real thing: uvicorn started through the CLI on a free TCP port, exercised with httpx.

TestClient proves the ASGI app; this proves the served artifact (HEAD framing, header
casing, query encoding, the CLI's config wiring) the way a client actually sees it.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from revx_emulator.signing import generate_keypair
from tests.conftest import API_KEY, sign_literal


class _AnyInt:
    def __eq__(self, other: object) -> bool:
        return isinstance(other, int) and not isinstance(other, bool)


ANY_INT = _AnyInt()


@dataclass
class Server:
    base_url: str
    private_key: Ed25519PrivateKey
    proc: subprocess.Popen[str]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Server]:
    from cryptography.hazmat.primitives import serialization

    work = tmp_path_factory.mktemp("emulator")
    private_pem, public_pem = generate_keypair()
    private_key = serialization.load_pem_private_key(private_pem, password=None)
    assert isinstance(private_key, Ed25519PrivateKey)
    (work / "public.pem").write_bytes(public_pem)
    (work / "keys.json").write_text(json.dumps({API_KEY: "public.pem"}))
    (work / "balances.json").write_text(
        json.dumps([{"currency": "USD", "available": "500.00", "reserved": "0.00"}])
    )
    port = _free_port()
    cmd = [
        sys.executable, "-m", "revx_emulator.cli", "serve",
        "--host", "127.0.0.1", "--port", str(port),
        "--keys", str(work / "keys.json"), "--balances", str(work / "balances.json"),
        "--default-region", "UK", "--log-level", "warning",
    ]  # fmt: skip
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 30
    while True:
        try:
            if httpx.get(f"{base}/readyz", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        if proc.poll() is not None or time.monotonic() > deadline:
            out = proc.stdout.read() if proc.stdout else ""
            proc.kill()
            pytest.fail(f"emulator did not become ready: rc={proc.returncode}\n{out}")
        time.sleep(0.1)
    try:
        yield Server(base, private_key, proc)
    finally:
        proc.terminate()  # exact PID, never a name match
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


@pytest.mark.parametrize("path", ["/healthz", "/readyz"])
def test_head_equals_get_over_real_http(server: Server, path: str) -> None:
    get = httpx.get(server.base_url + path)
    head = httpx.head(server.base_url + path)
    assert get.status_code == head.status_code == 200
    assert head.content == b""
    assert head.headers["content-length"] == get.headers["content-length"] == str(len(get.content))
    assert head.headers["content-type"] == get.headers["content-type"]
    get_h = {k: v for k, v in get.headers.items() if k != "date"}
    head_h = {k: v for k, v in head.headers.items() if k != "date"}
    assert get_h == head_h


def test_signed_request_over_real_http(server: Server) -> None:
    now_ms = time.time_ns() // 1_000_000
    path = "/api/1.0/balances"
    resp = httpx.get(
        server.base_url + path, headers=sign_literal(server.private_key, now_ms, "GET", path)
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == [
        {"currency": "USD", "available": "500.00", "reserved": "0.00", "total": "500.00"}
    ]
    tampered = sign_literal(server.private_key, now_ms, "GET", path)
    tampered["X-Revx-Signature"] = tampered["X-Revx-Signature"][:-6] + "AAAA=="
    assert httpx.get(server.base_url + path, headers=tampered).status_code == 401
    future = sign_literal(server.private_key, now_ms + 120_000, "GET", path)
    assert httpx.get(server.base_url + path, headers=future).status_code == 409


def test_query_encoding_over_real_http(server: Server) -> None:
    now_ms = time.time_ns() // 1_000_000
    path, query = "/api/1.0/orders/active", "order_states=new,partially_filled&symbols=BTC-USD"
    resp = httpx.get(
        f"{server.base_url}{path}?{query}",
        headers=sign_literal(server.private_key, now_ms, "GET", path, query),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"data": [], "metadata": {"next_cursor": "", "timestamp": ANY_INT}}


def test_public_defaults_from_cli_flags(server: Server) -> None:
    body = httpx.get(
        f"{server.base_url}/api/2.0/public/order-book/ETH-USD", params={"limit": 2}
    ).json()
    assert body["metadata"]["region"] == "UK", (
        "--default-region UK must apply when region is omitted"
    )
    assert len(body["data"]["asks"]) == 2 and body["data"]["asks"][-1]["price"] == "2496.50"
    err = httpx.get(
        f"{server.base_url}/api/1.0/public/candles/BTC-USD",
        params={"interval": 1, "since": 0, "until": 61_000_000},
    )
    assert (
        err.status_code == 400
        and err.json()["message"] == "Lookup window interval exceeds the limit of 1000 candles"
    )
    assert httpx.post(f"{server.base_url}/_admin/reset").json()["status"] == "ok"


def test_order_lifecycle_over_real_http(server: Server) -> None:
    now_ms = time.time_ns() // 1_000_000
    body = json.dumps(
        {
            "client_order_id": "int-1",
            "symbol": "BTC-USD",
            "side": "buy",
            "order_configuration": {
                "limit": {
                    "base_size": "0.0001",
                    "price": "79000.00",
                    "execution_instructions": ["post_only"],
                }
            },
        },
        separators=(",", ":"),
    ).encode()
    headers = sign_literal(server.private_key, now_ms, "POST", "/api/1.0/orders", body=body)
    headers["content-type"] = "application/json"
    resp = httpx.post(f"{server.base_url}/api/1.0/orders", content=body, headers=headers)
    assert resp.status_code == 200, resp.text
    ack = resp.json()["data"][0]
    assert ack["state"] == "new" and ack["client_order_id"] == "int-1"
    path = f"/api/1.0/orders/{ack['venue_order_id']}"
    order = httpx.get(
        server.base_url + path, headers=sign_literal(server.private_key, now_ms, "GET", path)
    ).json()["data"]
    assert order["status"] == "new" and order["price"] == "79000.00"
    balances = httpx.get(
        f"{server.base_url}/api/1.0/balances",
        headers=sign_literal(server.private_key, now_ms, "GET", "/api/1.0/balances"),
    ).json()
    assert balances[0]["reserved"] == "7.90"
    cancel = httpx.delete(
        server.base_url + path, headers=sign_literal(server.private_key, now_ms, "DELETE", path)
    )
    assert cancel.status_code == 200 and cancel.json()["data"][0]["state"] == "cancelled"


def test_rate_limit_429_over_real_http(server: Server) -> None:
    """Public bucket: 1/s per endpoint on the served artifact (limits are ON in the CLI)."""
    url = f"{server.base_url}/api/1.0/public/tickers"
    first = httpx.get(url)
    second = httpx.get(url)
    assert first.status_code == 200 and second.status_code == 429
    assert second.headers["retry-after"].isdigit() and int(second.headers["retry-after"]) <= 1000
    assert second.json()["message"] == "Rate limit exceeded"
    time.sleep(1.05)
    assert httpx.get(url).status_code == 200


def test_metrics_head_equals_get_over_real_http(server: Server) -> None:
    """Same status and headers; the body length may drift by a few bytes between the two
    requests because the bucket-token gauges refill with wall time (exact parity is proved on
    a frozen clock in tests/unit/test_metrics.py)."""
    url = f"{server.base_url}/metrics"
    httpx.head(url), httpx.get(url)  # warm-up (label rows)
    head, get = httpx.head(url), httpx.get(url)
    assert head.status_code == get.status_code == 200 and head.content == b""
    assert abs(int(head.headers["content-length"]) - len(get.content)) < 32
    head_h = {k: v for k, v in head.headers.items() if k not in ("date", "content-length")}
    get_h = {k: v for k, v in get.headers.items() if k not in ("date", "content-length")}
    assert head_h == get_h and get.headers["content-type"].startswith("text/plain")
    assert "revx_emulator_requests_total" in get.text


def test_dropped_connection_faults_over_real_tcp(server: Server) -> None:
    """``venue_down`` and ``timeout_after_accept`` close the socket after the status line:
    a real client sees a transport error, and the accepted order exists afterwards."""
    faults = f"{server.base_url}/_admin/faults"
    assert httpx.post(faults, json={"venue_down": {"remaining": 1}}).status_code == 200
    with pytest.raises(httpx.RemoteProtocolError):
        httpx.get(f"{server.base_url}/healthz")
    assert httpx.get(f"{server.base_url}/healthz").status_code == 200, "one request only"
    now_ms = time.time_ns() // 1_000_000
    body = json.dumps(
        {
            "client_order_id": "int-drop",
            "symbol": "BTC-USD",
            "side": "buy",
            "order_configuration": {"limit": {"base_size": "0.0001", "price": "78000.00"}},
        },
        separators=(",", ":"),
    ).encode()
    headers = sign_literal(server.private_key, now_ms, "POST", "/api/1.0/orders", body=body)
    headers["content-type"] = "application/json"
    assert httpx.post(faults, json={"timeout_after_accept": {"mode": "drop"}}).status_code == 200
    with pytest.raises(httpx.RemoteProtocolError):
        httpx.post(f"{server.base_url}/api/1.0/orders", content=body, headers=headers)
    httpx.delete(faults)
    active = httpx.get(
        f"{server.base_url}/api/1.0/orders/active",
        headers=sign_literal(server.private_key, now_ms, "GET", "/api/1.0/orders/active"),
    ).json()["data"]
    assert [o["client_order_id"] for o in active] == ["int-drop"], "created despite the drop"
    assert httpx.post(f"{server.base_url}/_admin/reset").status_code == 200
