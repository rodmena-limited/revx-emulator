"""Admin plane, configuration parsing (Decimal money, Ed25519-only keys) and the CLI helpers."""

from __future__ import annotations

import json
import os
import stat
from decimal import Decimal
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from revx_emulator.cli import build_config, build_parser, main
from revx_emulator.config import (
    EmulatorConfig,
    load_balances_file,
    load_keys_file,
    load_public_key,
    parse_balances,
)
from revx_emulator.signing import generate_keypair
from revx_emulator.state import MarketState
from tests.conftest import API_KEY


def test_reset_restores_mutated_state(client: TestClient) -> None:
    market: MarketState = client.app.state.market  # type: ignore[attr-defined]
    market.books["BTC/USD"]["UK"].bids.clear()
    book = "/api/2.0/public/order-book/BTC-USD"
    assert client.get(book, params={"region": "UK"}).json()["data"]["bids"] == []
    assert len(client.get(book, params={"region": "EEA"}).json()["data"]["bids"]) == 25, (
        "regions are separate"
    )
    resp = client.post("/_admin/reset")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok" and resp.json()["reset_count"] == 1
    assert len(client.get(book, params={"region": "UK"}).json()["data"]["bids"]) == 25


def test_state_endpoint_redacts_keys(client: TestClient) -> None:
    body = client.get("/_admin/state").json()
    assert body["config"]["api_keys"] == [API_KEY[:6] + "…"]
    assert API_KEY not in json.dumps(body)
    assert body["config"]["balances"][0]["available"] == "500.00"
    btc = body["market"]["symbols"]["BTC/USD"]
    assert (
        btc["regions"]["UK"]["best_bid"] == "79628.02"
        and btc["regions"]["UK"]["best_ask"] == "79642.55"
    )
    assert btc["trades"] == 200 and body["market"]["pairs"] == 453


def test_parse_balances_uses_decimal_and_validates() -> None:
    rows = parse_balances(
        [{"currency": "usd", "available": "1.10", "reserved": "2.20", "staked": "0.30"}]
    )
    assert rows[0].currency == "USD" and rows[0].total == Decimal("3.60")
    assert rows[0].to_wire() == {
        "currency": "USD",
        "available": "1.10",
        "reserved": "2.20",
        "staked": "0.30",
        "total": "3.60",
    }
    with pytest.raises(ValueError, match="floats are not accepted"):
        parse_balances([{"currency": "USD", "available": 1.1}])
    with pytest.raises(ValueError, match="non-negative"):
        parse_balances([{"currency": "USD", "available": "-1"}])
    with pytest.raises(ValueError, match="total must equal"):
        parse_balances([{"currency": "USD", "available": "1", "reserved": "1", "total": "3"}])
    with pytest.raises(ValueError, match="duplicate"):
        parse_balances([{"currency": "USD"}, {"currency": "usd"}])
    assert (
        parse_balances([{"currency": "USD", "available": "1", "reserved": "1", "total": "2"}])[
            0
        ].total
        == 2
    )


def test_keys_must_be_ed25519(tmp_path: Path) -> None:
    ec_pem = (
        ec.generate_private_key(ec.SECP256R1())
        .public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    with pytest.raises(ValueError, match="Ed25519"):
        load_public_key(ec_pem)
    _, public_pem = generate_keypair()
    assert load_public_key(public_pem) is not None


def test_load_keys_file_inline_and_relative_path(tmp_path: Path) -> None:
    _, pem_a = generate_keypair()
    _, pem_b = generate_keypair()
    (tmp_path / "b.pem").write_bytes(pem_b)
    keys_path = tmp_path / "keys.json"
    keys_path.write_text(
        json.dumps({"_comment": "ignored", "a" * 64: pem_a.decode(), "b" * 64: "b.pem"})
    )
    keys = load_keys_file(keys_path)
    assert set(keys) == {"a" * 64, "b" * 64}
    (tmp_path / "bad.json").write_text("[]")
    with pytest.raises(ValueError, match="JSON object"):
        load_keys_file(tmp_path / "bad.json")


def test_config_validation() -> None:
    with pytest.raises(ValueError, match="default_region"):
        EmulatorConfig(default_region="US")
    with pytest.raises(ValueError, match="non-negative"):
        EmulatorConfig(past_tolerance_ms=-1)


def test_cli_keygen_writes_private_key_0600_and_never_prints_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "keys"
    assert main(["keygen", "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    private_pem = (out / "private.pem").read_bytes()
    assert b"BEGIN PRIVATE KEY" in private_pem
    assert stat.S_IMODE(os.stat(out / "private.pem").st_mode) == 0o600
    assert load_public_key((out / "public.pem").read_bytes()) is not None
    assert "PRIVATE KEY" not in printed
    entry = json.loads(printed.split("keys.json entry (public key only):", 1)[1])
    ((api_key, path),) = entry.items()
    assert len(api_key) == 64 and Path(path) == (out / "public.pem").resolve()


def test_cli_build_config_missing_keys(tmp_path: Path) -> None:
    parser = build_parser()
    missing = str(tmp_path / "nope.json")
    with pytest.raises(SystemExit, match="keys file not found"):
        build_config(parser.parse_args(["serve", "--keys", missing]))
    cfg = build_config(
        parser.parse_args(["serve", "--keys", missing, "--keys-optional", "--default-region", "UK"])
    )
    assert cfg.api_keys == {} and cfg.default_region == "UK"
    balances = tmp_path / "balances.json"
    balances.write_text(json.dumps([{"currency": "USD", "available": "12.34", "reserved": "0"}]))
    assert load_balances_file(balances)[0].available == Decimal("12.34")
    cfg = build_config(parser.parse_args(["serve", "--balances", str(balances)]))
    assert cfg.balances[0].to_wire()["total"] == "12.34"
