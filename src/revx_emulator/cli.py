"""Command line: ``revx-emulator serve`` and ``revx-emulator keygen``."""

from __future__ import annotations

import argparse
import json
import logging
import secrets
import sys
from pathlib import Path

from revx_emulator import __version__
from revx_emulator.config import (
    DEFAULT_BALANCES,
    DEFAULT_REGION,
    REGIONS,
    EmulatorConfig,
    load_balances_file,
    load_keys_file,
    packaged_fixtures_dir,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="revx-emulator", description="Revolut X REST API emulator"
    )
    parser.add_argument("--version", action="version", version=f"revx-emulator {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="run the HTTP emulator")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8305)
    serve.add_argument(
        "--fixtures", type=Path, default=packaged_fixtures_dir(), help="fixture directory"
    )
    serve.add_argument(
        "--keys", type=Path, default=None, help="JSON: api_key -> Ed25519 public key PEM/path"
    )
    serve.add_argument(
        "--keys-optional",
        action="store_true",
        help="start without authenticated access when --keys is missing instead of failing",
    )
    serve.add_argument("--balances", type=Path, default=None, help="JSON list of balance rows")
    serve.add_argument("--default-region", choices=REGIONS, default=DEFAULT_REGION)
    serve.add_argument("--future-tolerance-ms", type=int, default=5_000)
    serve.add_argument("--past-tolerance-ms", type=int, default=60_000)
    serve.add_argument("--log-level", default="info")

    keygen = sub.add_parser("keygen", help="generate an Ed25519 key pair and an API key id")
    keygen.add_argument(
        "--out", type=Path, required=True, help="directory for private.pem / public.pem"
    )
    return parser


def build_config(args: argparse.Namespace) -> EmulatorConfig:
    api_keys = {}
    if args.keys is not None:
        if args.keys.exists():
            api_keys = load_keys_file(args.keys)
        elif not args.keys_optional:
            raise SystemExit(
                f"keys file not found: {args.keys} (pass --keys-optional to run without auth)"
            )
    balances = load_balances_file(args.balances) if args.balances else DEFAULT_BALANCES
    return EmulatorConfig(
        fixtures_dir=args.fixtures,
        api_keys=api_keys,
        balances=balances,
        default_region=args.default_region,
        future_tolerance_ms=args.future_tolerance_ms,
        past_tolerance_ms=args.past_tolerance_ms,
    )


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from revx_emulator.app import create_app

    logging.basicConfig(
        level=args.log_level.upper(), format="%(asctime)s %(name)s %(levelname)s %(message)s"
    )
    config = build_config(args)
    app = create_app(config)
    market = app.state.market
    if not market.loaded:
        print(f"fixtures failed to load: {market.load_error}", file=sys.stderr)
        return 2
    logging.getLogger("revx_emulator").info(
        "serving symbols=%s api_keys=%d region_default=%s",
        market.symbols(),
        len(config.api_keys),
        config.default_region,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)
    return 0


def cmd_keygen(args: argparse.Namespace) -> int:
    from revx_emulator.signing import generate_keypair

    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)
    private_pem, public_pem = generate_keypair()
    private_path, public_path = out / "private.pem", out / "public.pem"
    private_path.touch(mode=0o600, exist_ok=True)
    private_path.write_bytes(private_pem)
    private_path.chmod(0o600)
    public_path.write_bytes(public_pem)
    api_key = secrets.token_hex(32)  # 64 hex chars, same length as a real Revolut X key id
    print(f"private key: {private_path} (mode 0600 — never commit, never log)")
    print(f"public key:  {public_path}")
    print("keys.json entry (public key only):")
    print(json.dumps({api_key: str(public_path.resolve())}, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "serve":
        return cmd_serve(args)
    if args.command == "keygen":
        return cmd_keygen(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
