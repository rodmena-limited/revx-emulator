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
    ACCOUNT_REGION,
    DAY_WINDOWS,
    DEFAULT_BALANCES,
    DEFAULT_REGION,
    DEFAULT_SYMBOLS,
    DUPLICATE_MODES,
    FEEDS,
    FILL_MODELS,
    POST_ONLY_REJECT_MODES,
    REGIONS,
    EmulatorConfig,
    EngineConfig,
    FeedConfig,
    LimitsConfig,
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
    serve.add_argument(
        "--default-region",
        choices=REGIONS,
        default=DEFAULT_REGION,
        help="public endpoints' region when the request omits one (measured: EEA)",
    )
    serve.add_argument(
        "--account-region",
        choices=REGIONS,
        default=ACCOUNT_REGION,
        help="the book the account trades on and /1.0 market data serves (measured: UK)",
    )
    serve.add_argument("--future-tolerance-ms", type=int, default=4_500)
    serve.add_argument("--past-tolerance-ms", type=int, default=30_000)
    serve.add_argument("--log-level", default="info")
    # feed
    serve.add_argument("--feed", choices=FEEDS, default="fixtures")
    serve.add_argument("--replay-dir", type=Path, default=None, help="tapes for --feed replay")
    serve.add_argument("--replay-speed", type=float, default=1.0)
    serve.add_argument("--redis-url", default="redis://127.0.0.1:6379/2")
    serve.add_argument(
        "--symbols", default=",".join(DEFAULT_SYMBOLS), help="comma list for redis/synthetic"
    )
    serve.add_argument("--seed", type=int, default=0, help="synthetic feed + engine RNG seed")
    serve.add_argument("--step-ms", type=int, default=500, help="synthetic step period")
    serve.add_argument("--pump-interval-ms", type=int, default=250, help="0 = only on requests")
    # engine
    serve.add_argument("--fill-model", choices=FILL_MODELS, default="queue")
    serve.add_argument("--duplicate-client-order-id", choices=DUPLICATE_MODES, default="reject")
    serve.add_argument("--post-only-reject", choices=POST_ONLY_REJECT_MODES, default="ack_rejected")
    # limits
    serve.add_argument("--no-rate-limits", action="store_true")
    serve.add_argument("--day-window", choices=DAY_WINDOWS, default="rolling")
    serve.add_argument(
        "--replace-counts-as-placement",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="a PUT replace also spends a placement token (base case: on)",
    )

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
    if args.feed == "replay" and args.replay_dir is None:
        raise SystemExit("--feed replay needs --replay-dir DIR")
    symbols = tuple(s.strip().upper() for s in args.symbols.split(",") if s.strip())
    return EmulatorConfig(
        fixtures_dir=args.fixtures,
        api_keys=api_keys,
        balances=balances,
        default_region=args.default_region,
        account_region=args.account_region,
        future_tolerance_ms=args.future_tolerance_ms,
        past_tolerance_ms=args.past_tolerance_ms,
        limits=LimitsConfig(
            enabled=not args.no_rate_limits,
            day_window=args.day_window,
            replace_counts_as_placement=args.replace_counts_as_placement,
        ),
        feed=FeedConfig(
            kind=args.feed,
            seed=args.seed,
            step_ms=args.step_ms,
            replay_dir=args.replay_dir,
            replay_speed=args.replay_speed,
            redis_url=args.redis_url,
            symbols=symbols,
            pump_interval_ms=args.pump_interval_ms,
        ),
        engine=EngineConfig(
            fill_model=args.fill_model,
            seed=args.seed,
            duplicate_client_order_id=args.duplicate_client_order_id,
            post_only_reject_mode=args.post_only_reject,
        ),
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
        "serving symbols=%s api_keys=%d region_default=%s account=%s feed=%s model=%s limits=%s",
        market.symbols(),
        len(config.api_keys),
        config.default_region,
        config.account_region,
        config.feed.kind,
        config.engine.fill_model,
        "on" if config.limits.enabled else "off",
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
