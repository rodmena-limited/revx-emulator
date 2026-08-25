# revx-emulator v0 skeleton — EARS specification

Ticket: crypto-trader **0010 / revx-emulator-v0.1** (issuedb id 11 in the crypto-trader
tracker); this file is the SPECS/ copy and must be kept in sync with the ticket.
Scope of this ticket: the faithful **skeleton** — app factory, health probes, public
market data from recorded fixtures, Ed25519 verification, balances, admin, CLI, tooling.
The matching engine, token buckets and fill models are the next ticket.

## Ubiquitous

- U1. The emulator SHALL never open a connection to any Revolut host.
- U2. Every source file under `src/`, `tests/` and `scripts/` SHALL be ≤ 500 lines (CI fails > 550).
- U3. Monetary quantities SHALL be handled as `Decimal` and serialised as strings; floats SHALL be rejected in configuration.
- U4. Error bodies SHALL have the shape `{"message", "error_id", "timestamp"}` in that key order, `error_id` a UUID, `timestamp` epoch ms.
- U5. The emulator SHALL never log an API key or signature in full (6/8-character prefixes only).
- U6. Symbols in paths and query strings SHALL use the hyphen form (`BTC-USD`); response bodies SHALL use the slash form (`BTC/USD`).

## Health probes

- H1. WHEN a client issues `HEAD /healthz` or `HEAD /readyz`, the emulator SHALL respond with the same status code and the same headers as the equivalent `GET`, with an empty body.
- H2. WHILE the fixtures have not loaded, `GET`/`HEAD /readyz` SHALL return 503 with `{"status": "degraded", "load_error": …}`; `/healthz` SHALL still return 200.
- H3. IF a probe receives a method other than GET/HEAD, THEN the emulator SHALL return 405 with an `Allow` header containing GET and HEAD.

## Public market data (no authentication)

- P1. `GET /api/1.0/public/configuration/pairs` SHALL return the recorded `pairs.json` byte for byte.
- P2. `GET /api/2.0/public/order-book/{symbol}` SHALL return `{"data": {"asks": [...], "bids": [...]}, "metadata": {"region", "timestamp"}}` with asks and bids in **descending** price order, exactly as recorded; WHEN `limit=N` is given it SHALL return the N best levels per side (best ask = lowest price, still presented descending).
- P3. WHEN `region=UK` or `region=EEA` is requested, `metadata.region` SHALL echo it; WHEN `region` is omitted, it SHALL be `EEA` (as measured) unless configured otherwise; WHEN `region` is anything else the emulator SHALL return 400.
- P4. WHEN an unknown symbol is requested on any public route, the emulator SHALL return 400 `{"message": "No such pair: <symbol as given>", …}` (recorded body).
- P5. `GET /api/1.0/public/trades/all?symbol=` SHALL return trades newest first, paginated with `metadata.next_cursor = base64("date=<ts>;id=<id>")` of the last row when the page is full; following the cursor SHALL yield the strictly older rows with no gaps or duplicates; `start_date`/`end_date` (ms) SHALL be inclusive; `symbol` SHALL be required; a malformed cursor SHALL be 400.
- P6. `GET /api/1.0/public/candles/{symbol}?interval=&since=&until=` SHALL reject windows of more than 1000 candles with 400 and the recorded message `Lookup window interval exceeds the limit of 1000 candles`, SHALL accept exactly 1000, and SHALL return ascending OHLCV rows `{start, open, high, low, close, volume}` aggregated from the seeded tape (empty buckets omitted) with `metadata.region` echoed.
- P7. `GET /api/1.0/public/tickers` SHALL return one row per seeded symbol with `symbol,bid,ask,mid,last_price,low_24h,high_24h,price_change_24h,volume_24h` consistent with the seeded book/tape; `symbols=` SHALL filter; unknown symbols SHALL be dropped, not errors.
- P8. `GET /api/1.0/public/configuration/currencies` SHALL return a map keyed by currency code covering every base and quote in `pairs.json`.
- P9. Malformed query parameters SHALL produce a 400 with the venue error shape (never FastAPI's 422).

## Authentication (`/api/**` except `/api/*/public/`)

- A1. The emulator SHALL rebuild the message `timestamp + METHOD + path-from-/api + query-without-? + raw body` and verify the base64 Ed25519 signature in `X-Revx-Signature` against the public key configured for `X-Revx-API-Key`.
- A2. IF the key is unknown, a header is missing/malformed, or the signature does not verify, THEN the emulator SHALL return 401 `{"message": "Unauthorized", …}`.
- A3. IF the timestamp exceeds `now + future_tolerance`, THEN the emulator SHALL return 409 `{"message": "Request timestamp is in the future", …}` (measured); IF it is older than `now − past_tolerance` THEN 401.
- A4. Verification SHALL happen before routing, so unknown protected paths without valid auth SHALL be 401 (404 with valid auth).
- A5. `GET /api/1.0/balances` SHALL return the configured rows `[{"currency","available","reserved"[,"staked"],"total"}]` with `total = available + reserved (+ staked)` computed in `Decimal`.
- A6. Order, fill, private-trade, authenticated market-data and transaction routes SHALL return 501 with the venue error shape plus `"pending": "matching-engine"` until the next ticket.

## Admin and CLI

- M1. `POST /_admin/reset` SHALL reload the fixtures from disk and report `reset_count`; `GET /_admin/state` SHALL describe loaded symbols, balances and configuration with API keys redacted.
- M2. `revx-emulator serve --port --fixtures --keys --balances --default-region` SHALL start uvicorn with the given configuration; `revx-emulator keygen --out DIR` SHALL write `private.pem` (mode 0600) and `public.pem` and print a 64-hex key id without printing the private key.

## Quality gates (quantified)

- Q1. `make gate` (ruff, ruff-format, mypy --strict, unit, integration, line cap, secret scan) SHALL pass on Python 3.12 in ≤ 5 minutes.
- Q2. Conformance tests SHALL compare against `tests/fixtures/` (the venue's bytes), and every negative assertion SHALL have a known-positive or negative control in the same test (HEAD parity vs a GET-only route; byte equality vs a different limit; unknown-pair error vs a real pair; secret scan vs a planted key; line cap vs an oversize file).
- Q3. The integration suite SHALL exercise the served artifact (uvicorn over TCP via the CLI), not only the ASGI app.

## Verification record (2026-08-25)

See the ticket comment / orchestrator report: `uv sync`, `make gate` output pasted verbatim.

## Deliberately not done here

Matching engine, order state machine, post-only rejection, replace semantics, token buckets
with 429 `Retry-After` (ms), fill models, `/_admin/faults`, authenticated order book in its
verbose wire shape (`aid/anm/s/p/pc/pn/q/qc/qn/ve/no/ts/pdt`), Redis/replay feeds.
