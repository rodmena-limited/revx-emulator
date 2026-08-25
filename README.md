# revx-emulator

A local, self-contained **test double for the Revolut X crypto-exchange REST API**
(`https://revx.revolut.com/api/`). It exists so the trading system can be exercised
end to end — signing, market-data parsing, order flow, fault handling — at zero cost
and without a venue sandbox (Revolut X has none).

The emulator **never contacts the real venue**. Market data is served from recorded
fixtures; authenticated routes verify Ed25519 request signatures with the venue's own
message construction; the order surface is pending the matching-engine ticket and
answers `501` with a clear body until then.

## Status — v0 skeleton

| Area | State |
|---|---|
| `GET`/`HEAD` `/healthz`, `/readyz` | done — HEAD identical to GET (status, headers), empty body; `/readyz` is 503 until fixtures load |
| Public market data (`/api/2.0/public/order-book/{symbol}`, `/api/1.0/public/{tickers,trades/all,candles/{symbol},configuration/{pairs,currencies}}`) | done — byte-conformant to recorded responses where a recording exists |
| Ed25519 signature verification for `/api/**` (except `/api/*/public/`) | done — 401 unknown key / bad signature / stale timestamp, **409** future timestamp (measured) |
| `GET /api/1.0/balances`, `GET /api/1.0/configuration/{pairs,currencies}` (authenticated) | done — balances from config, strings, `Decimal` arithmetic |
| Orders, fills, private trades, authenticated market data, transactions | **pending** — `501` `{"message": "Not implemented …", "pending": "matching-engine"}` |
| Rate limits / 429 `Retry-After`, post-only rejection, replace semantics, fill models, fault injection | **pending** (revx-emulator v0.1, crypto-trader ticket 0010) |
| Admin: `POST /_admin/reset`, `GET /_admin/state` | done (keys redacted in output) |

## Quick start

```sh
uv sync
uv run revx-emulator keygen --out ./keys          # Ed25519 pair + a 64-hex API key id
# put the printed {api_key: public.pem path} into keys.json, then:
uv run revx-emulator serve --port 8305 --keys keys.json
curl -s 'http://127.0.0.1:8305/api/2.0/public/order-book/BTC-USD?limit=5&region=UK'
curl -sI http://127.0.0.1:8305/healthz               # HEAD works
```

Point `revx-client` (or anything else) at `http://127.0.0.1:8305` instead of
`https://revx.revolut.com`; paths are identical (`/api/1.0/...`, `/api/2.0/...`).

### CLI

```
revx-emulator serve [--host 127.0.0.1] [--port 8305] [--fixtures DIR] [--keys keys.json]
                    [--keys-optional] [--balances balances.json] [--default-region EEA|UK]
                    [--future-tolerance-ms 5000] [--past-tolerance-ms 60000] [--log-level info]
revx-emulator keygen --out DIR
```

`keys.json` maps API key id → Ed25519 **public** key (inline PEM or a path relative to the
file; keys starting with `_` are comments). `balances.json` is a list of
`{"currency","available","reserved"[,"staked"]}` rows with string amounts. See `examples/`.

### Docker

```sh
docker build -t revx-emulator .
docker run --rm -p 8305:8305 -v "$PWD/keys.json:/app/keys.json:ro" revx-emulator
```

## What is measured vs assumed

Everything marked *measured* was observed on the real venue on 2026-08-25 and is
reproduced byte-for-byte (recordings under `tests/fixtures/`, seeds under
`src/revx_emulator/fixtures/`). Everything marked *assumed* is a documented guess to be
replaced once the live contract suite (crypto-trader ticket 0009) records the truth.

**Measured**
- Signing message = `timestamp_ms + METHOD + path-from-/api + query-without-? + minified-JSON-body`,
  Ed25519 (pure), base64 standard alphabet; headers `X-Revx-API-Key`, `X-Revx-Timestamp`,
  `X-Revx-Signature`. Cross-checked against Revolut's own TypeScript client.
- Future timestamp → **409** `{"message": "Request timestamp is in the future", ...}`.
- Error shape `{"message", "error_id", "timestamp"}` in that key order; unknown pair →
  400 `No such pair: ETH-BTC` (symbol echoed in path form).
- Public order book: asks **descending**, bids descending; `metadata.region` echoes the
  request, defaulting to `EEA` when omitted; `metadata.timestamp` in ms.
- Candles: windows over 1000 candles → 400 `Lookup window interval exceeds the limit of 1000 candles`.
- Trades: newest first; `metadata.next_cursor` = base64(`date=<ts>;id=<id>`) of the last row.
- `configuration/pairs`: dict keyed `BTC/USD`, 453 pairs, strings for every step/size, `slippage: 5`.

**Assumed (not yet recorded)**
- Timestamp skew tolerances (5 s future / 60 s past) and the message for a stale timestamp
  (`401 Unauthorized`). Check order: key → signature → clock; a future timestamp with a bad
  signature is 401, not 409.
- The signature is verified over the **raw bytes sent** (path, query, body). A client that
  signs something other than what it sends is rejected here; whether the venue re-minifies is
  unknown.
- Tickers row shape (`symbol,bid,ask,mid,last_price,low_24h,high_24h,price_change_24h,volume_24h`)
  and candle row shape (`start,open,high,low,close,volume`) come from the venue's docs / TypeScript
  client; both are synthesised from the seeded book and tape. `*_24h` values cover whatever tape
  is seeded (~40 min in the shipped fixtures).
- `currencies.json` is synthesised from `pairs.json` (shape from the TypeScript client).
- Defaults: trades page size 200, candles interval 60 min, order-book limit = all seeded levels.
- Malformed parameters → 400 (venue shape), unknown region → 400 `Invalid region: X`,
  unknown symbol in `tickers?symbols=` → filtered out (empty `data`), not an error.
- Both regions are seeded from the same (EEA-recorded) book until region-specific recordings exist;
  drop `order_book_BTC-USD_UK.json` into the fixtures dir to seed the UK book separately.

## Repository layout

```
src/revx_emulator/
  app.py          create_app(config) — routers, error handlers, signature middleware
  auth.py         RequestVerifier + pure-ASGI SignatureMiddleware (redacted logging)
  signing.py      message construction, signing helper, key generation
  config.py       EmulatorConfig, Balance (Decimal), keys/balances loaders
  state.py        MarketState seeded from fixtures; books, tape, cursor pagination
  candles.py      window validation (1000 cap) + OHLCV aggregation
  tickers.py      ticker rows from book + tape
  routes/         health, public, private (balances + 501 stubs), admin
  fixtures/       seed data (README explains provenance)
tests/unit        TestClient suites (conformance, auth, candles, health, admin, hygiene)
tests/integration real uvicorn over TCP via the CLI
scripts/          file-size cap and secret scans used by `make gate`
SPECS/            EARS specification per ticket
```

## Development

```sh
make lint        # ruff check + format check
make type        # mypy --strict
make test-unit   # tests/unit
make test-int    # tests/integration (spawns uvicorn on a free port)
make ci          # lint type test-unit test-int
make gate        # ci + 500/550-line cap + no key material in tree
```

CI runs `.rodmena/ci.yml` on ci.rodmena.co.uk (no GitHub Actions). Python 3.12 is the
production interpreter (FreeBSD hosts); `.python-version` pins it for uv.

## License

Apache-2.0 — see `LICENSE`.
