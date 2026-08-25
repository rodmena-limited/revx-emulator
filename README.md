# revx-emulator

A local, self-contained **test double for the Revolut X crypto-exchange REST API**
(`https://revx.revolut.com/api/`). It exists so the trading system can be exercised
end to end — signing, market-data parsing, order flow, fault handling — at zero cost
and without a venue sandbox (Revolut X has none).

The emulator **never contacts the real venue**. Market data comes from recorded fixtures, a
seeded synthetic walk, replayed tapes or the crypto-trader recorder's Redis keys; authenticated
routes verify Ed25519 request signatures with the venue's own message construction; orders are
matched against the displayed book with three selectable fill models, the venue's rate limits and
a switchable fault set.

## Status — v0.1

| Area | State |
|---|---|
| `GET`/`HEAD` `/healthz`, `/readyz`, `/metrics` | done — HEAD identical to GET; Prometheus metrics (requests by route/status, fills by model, 429s and bucket tokens, open orders, active faults) |
| Public market data (`/api/2.0/public/order-book/{symbol}`, `/api/1.0/public/{tickers,trades/all,candles/{symbol},configuration/*}`) | done — byte-conformant to recorded responses; tickers carry `quote_volume_24h: ""` + `region` per row (`metadata` = `{timestamp}` as recorded); an unknown `symbols=` entry is the recorded 400 `No such pair: X`; candles fill empty buckets with flat candles; trades windows are `[start, end)`; a cursor walk with no `start_date` ends after ~24 h; the last partial page carries `next_cursor: ""` |
| Authenticated market data (`/api/1.0/{order-book/{symbol},trades/all/{symbol},tickers,candles/{symbol}}`) | done — abbreviated wire shapes (`aid/anm/s/p/pc/pn/q/qc/qn/ve/no/ts/pdt`, `tid/tdt/…`), `metadata.timestamp` only; served from the **account ladder** (`--account-region`, measured UK) — the very snapshot the engine matches on, so auth market data and fills can never disagree; the crypto-trader recorder runs in AUTH mode against it |
| Ed25519 verification | done — 401 bad key/signature; **409** future (> +4.5 s) and stale (< −30 s) timestamps, as measured |
| Feeds: `--feed fixtures` / `synthetic` (seeded walk) / `replay DIR` (jsonl + L2 codec, datashard optional) / `redis` (the recorder's `ct:` keys and streams) | done — the emulator never reads the venue |
| Matching: post-only (reject on cross), `allow_taker`, market ioc (9 bps taker), replace (new id + `previous_order_id`), cancel, cancel-all, `reserved` accounting, private trades, `orders/fills/{id}`, `orders/active`, `orders/historical` | done |
| Fill models: trade-through, queue + prints, intensity λ(δ)=A·e^{−kδ} — one active, all three reported side by side; golden hashes pinned (model output AND engine settlement `fills_hash`) | done |
| Rate limits: place 10/s + 1,000/day (rolling\|utc), replace 10/s (+ placement, switchable), cancel 100/s + 1,000/min, public 1/s per endpoint, auth MD 100/s + 1,000/min (`trades/private` costs 1 token per requested day); 429 + `Retry-After` ms; every rule tested at its real size in both directions | done |
| Faults (`/_admin/faults`): 429 storm, 5xx on POST, timeout-after-accept (drop/delay), malformed body, duplicate/out-of-order fills, clock skew, revoked key, venue down, post-only race | done, each with on/off tests |
| Conformance: real `revx-client` fixtures replayed through the emulator; `revx-client` itself drives the whole surface in tests | done |
| `GET /api/1.0/transactions` | **pending** (no recording) — 501 |

## Quick start

```sh
uv sync
uv run revx-emulator keygen --out ./keys          # Ed25519 pair + a 64-hex API key id
# put the printed {api_key: public.pem path} into keys.json, then:
uv run revx-emulator serve --port 8305 --keys keys.json --feed synthetic --seed 42
curl -s 'http://127.0.0.1:8305/api/2.0/public/order-book/BTC-USD?limit=5&region=UK'
curl -sI http://127.0.0.1:8305/healthz               # HEAD works
curl -s http://127.0.0.1:8305/_admin/state | jq .engine.fill_models
curl -s -XPOST http://127.0.0.1:8305/_admin/faults -d '{"storm_429": {"retry_after_ms": 1000, "remaining": 5}}'
```

Point `revx-client` (or anything else) at `http://127.0.0.1:8305` instead of
`https://revx.revolut.com`; paths are identical (`/api/1.0/...`, `/api/2.0/...`).

### CLI

```
revx-emulator serve [--host 127.0.0.1] [--port 8305] [--fixtures DIR] [--keys keys.json]
                    [--keys-optional] [--balances balances.json] [--default-region EEA|UK]
                    [--account-region UK|EEA]
                    [--future-tolerance-ms 4500] [--past-tolerance-ms 30000] [--log-level info]
                    [--feed fixtures|synthetic|replay|redis] [--replay-dir DIR] [--replay-speed 1.0]
                    [--redis-url redis://127.0.0.1:6379/2] [--symbols BTC-USD,ETH-USD]
                    [--seed 0] [--step-ms 500] [--pump-interval-ms 250]
                    [--fill-model trade_through|queue|intensity]
                    [--duplicate-client-order-id reject|accept] [--post-only-reject ack_rejected|http_400]
                    [--no-rate-limits] [--day-window rolling|utc] [--[no-]replace-counts-as-placement]
revx-emulator keygen --out DIR
```

### Feeds

| `--feed` | Source | Notes |
|---|---|---|
| `fixtures` (default) | the packaged/`--fixtures` books and tapes | static; push more with `POST /_admin/feed` |
| `synthetic` | seeded random walk (`--seed`, `--step-ms`) | deterministic: same seed + same clock steps → same books, prints and ids |
| `replay` | `--replay-dir DIR`: `*.jsonl` rows (recorder spill format: L2 step-unit rows, Redis `book_payload` rows, trade rows) and datashard tables (`pip install revx-emulator[replay]`) | replayed by timestamp at `--replay-speed`; `/_admin/state` shows `exhausted` |
| `redis` | the crypto-trader recorder's db2 keys: `ct:md:book:<SYM>`, `ct:stream:book:<SYM>` (field `j`, filtered by the live `run_id`), `ct:md:trades:<SYM>`, `ct:md:origin`, `ct:hb:recorder` | a dead recorder (expired 3-s key) serves nothing; Redis errors are counted, never fatal |

The feed is pumped before every `/api/**` request and every `--pump-interval-ms` in the
background (`0` = only on requests; `POST /_admin/advance` pumps once, which is how tests drive a
frozen clock).

### Fill models

Resting orders are filled by the ACTIVE model (`--fill-model`); the other two shadow the same
feed and are reported side by side in `GET /_admin/state` → `engine.fill_models` (fills, filled
quantity, sha256 of the fill sequence):

- `trade_through` — fills only when a print trades strictly through the order's price, for the print's quantity;
- `queue` (default) — queue position = displayed quantity at the level at placement; at-price prints consume the queue first, displayed cancels shrink it proportionally, through prints fill outright;
- `intensity` — Poisson fills at λ(δ) = A·e^{−kδ} (δ in bps from the mid, `A=0.2/s`, `k=0.05`), seeded.

A book that crosses a resting price fills it in every model (a bid is crossed by an ask at or
under it, an ask by a bid at or over it). Market and `allow_taker` executions do not go through
the models: they walk the displayed book at the 9 bps taker fee. `tests/unit/test_golden_hash.py`
pins two digests per model for the synthetic feed (seed 42): the model's own fill sequence and
the engine's settlement digest (`/_admin/state` → `engine.fills_hash`: trade ids, fees, maker
flags). Re-pinned 2026-08-25 after the sell-side crossing fix (the earlier pins certified three
spurious sell fills on the first advance).

### Regions

Public endpoints serve one book per region (`region=UK|EEA`, `--default-region` when omitted;
measured: EEA). The account is bound to one region (`--account-region`, measured: the UK
account's `/1.0` book equals the public `region=UK` book): that region's ladder is what the
engine matches on and what `/1.0/order-book` and `/1.0/tickers` serve. A region-tagged feed
update (the recorder's `metadata_region`, a replay tape, `POST /_admin/feed {"region": ...}`)
moves its own region; a region that has never had a tagged update of its own mirrors it
instead of sitting on stale fixture data; an untagged update moves both. `/_admin/state` →
`market.symbols[<pair>].account` shows the ladder in force and `fed_regions` which regions
have their own feed.

### Rate limits and faults

Measured on the venue (2026-08-25) and reproduced as token buckets on the venue clock: placement
10/s **and** 1,000/day (`--day-window rolling|utc`), replace 10/s (a PUT also spends a placement
unless `--no-replace-counts-as-placement`), cancel 100/s + 1,000/min, public 1/s **per endpoint**
(UK/EEA books share one bucket; `configuration/pairs` and `configuration/currencies` are separate
endpoints), authenticated market data 100/s + 1,000/min where `/1.0/trades/private` costs one
token per requested day of its `start_date`/`end_date` window. A refusal is 429
`{"message": "Rate limit exceeded", …}` with `Retry-After` in **milliseconds**. Bucket state is in
`/_admin/state` → `limits` and on `/metrics`. `--no-rate-limits` switches every bucket off.

`POST /_admin/faults {"<fault>": {...} | true | false}` switches faults; `GET` lists them,
`DELETE /_admin/faults[/name]` clears. `remaining: N` auto-clears after N hits.

| Fault | Effect |
|---|---|
| `storm_429` `{retry_after_ms, paths}` | every `/api/**` request → 429 |
| `post_5xx` `{status}` | `POST /orders` → 5xx before the engine (nothing created) |
| `timeout_after_accept` `{mode: drop\|delay, delay_ms}` | order created, then the connection closes after the status line (`drop`) or the response is held (`delay`) |
| `malformed_body` `{mode: truncate\|garbage, paths}` | 2xx bodies truncated / replaced |
| `duplicate_fills`, `out_of_order_fills` | fill rows doubled / reversed on `orders/fills`, `trades/private` |
| `clock_skew` `{offset_ms}` | the whole venue clock moves (signature windows, timestamps, buckets) |
| `revoked_key` `{api_key}` | 401 for that key id only |
| `venue_down` `{duration_ms \| remaining}` | connections closed without a response (`/_admin` stays reachable) |
| `post_only_race` `{remaining}` | the next N post-only orders are rejected as crossing |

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
- Clock window: +4.5 s accepted, +5 s → 409; −30 s accepted, −45 s → **409** (not 401).
- Rate-limit rules and the 429 body/`Retry-After`-in-ms quirk (see above).
- Authenticated wire shapes (`tests/fixtures/revx_client/`): abbreviated book levels and trades,
  `tid` = 32-hex of the public dashed id, `metadata` without `region`, empty pages with
  `next_cursor: ""`, tickers with `quote_volume_24h: ""`, candles with flat empty buckets.
- Trades windows `[start, end)`; a cursor-only walk without `start_date` ends after ~24 h; candles
  ≤ 1,000 per request, 1-m history rolling ~30 d; quote step $0.01, base step 1e-8, min notional $0.10.
- Fees 0 % maker / 9 bps taker (on the order as `total_fee`; fill rows carry no fee fields).
- `time_in_force` cannot be set (limit = gtc, market = ioc): an order configuration carrying it
  (or any unknown key) is refused with 400 (the message text is assumed).
- Private trades cost one auth-market-data token per requested day.
- The account's authenticated book equals the public `region=UK` book (`--account-region UK`).
- Public tickers: `metadata` is `{timestamp}` only, `region` is on every row (tickers_uk.json).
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
- The stale-timestamp message text (`Request timestamp is too old`; the 409 is measured). Check
  order: key → signature → clock; a future timestamp with a bad signature is 401, not 409.
- The post-only rejection body (crypto-trader #18 records it): an ack with `state: "rejected"`,
  switchable to HTTP 400 (`--post-only-reject http_400`).
- Order object keys (`id, client_order_id, symbol, side, type, quantity, filled_quantity,
  leaves_quantity, amount, filled_amount, price, average_fill_price, total_fee, fee_currency,
  status, time_in_force, execution_instructions, previous_order_id, created_date, updated_date`)
  and fill-row keys (`tid, oid, p, q, s, im, tdt, pdt, aid, pc, qc, ve`) follow the docs and
  revx-client's models; only the empty pages are recorded.
- Order reads (`orders/*`) and `balances` are not rate-limited; market-order slippage is not applied.
- `DELETE /1.0/orders/{id}` answers the same `{"data": [ack]}` envelope as POST/PUT/cancel-all
  (no cancel recording yet).
- The public trades endpoint's last partial page carries `next_cursor: ""` (only full pages are
  recorded; every recorded last page elsewhere uses the `""` sentinel).
- The ~24 h cursor-only quirk was measured on the PUBLIC trades endpoint only and is not applied
  to `/1.0/trades/all` (unmeasured there).
- `configuration/pairs` and `configuration/currencies` are separate 1/s buckets (only the UK/EEA
  book sharing is measured).
- The signature is verified over the **raw bytes sent** (path, query, body). A client that
  signs something other than what it sends is rejected here; whether the venue re-minifies is
  unknown.
- Ticker `*_24h` values cover the last 24 h of whatever tape is loaded (~40 min in the shipped
  fixtures); candles before the first traded bucket of a window are not returned.
- `currencies.json` is synthesised from `pairs.json` (shape from the TypeScript client).
- Defaults: trades page size 200, candles interval 60 min, order-book limit = all seeded levels.
- Malformed parameters → 400 (venue shape), unknown region → 400 `Invalid region: X`.
- Both regions are seeded from the same (EEA-recorded) book until region-specific recordings exist;
  drop `order_book_BTC-USD_UK.json` into the fixtures dir to seed the UK book separately (see
  *Regions* above for how feed updates move them).

## Repository layout

```
src/revx_emulator/
  app.py          create_app(config, feed=None) — middleware stack (metrics → faults → signature
                  → rate limits → feed advance), lifespan pump loop
  auth.py         RequestVerifier + pure-ASGI SignatureMiddleware (409 skew, revoked-key fault)
  signing.py      message construction, signing helper, key generation
  clock.py        VenueClock (base clock + skew offset)
  config.py       EmulatorConfig, LimitsConfig, FeedConfig, EngineConfig, Balance loaders
  state.py        MarketState: fixture books/tapes per region, the account ladder, feed
                  updates (region mirroring), cursor pagination
  wire.py         authenticated abbreviated shapes (levels, trades, fill rows)
  candles.py      window validation (1000 cap), flat gaps, 30-d 1-m history
  tickers.py      ticker rows (quote_volume_24h "", region on public only)
  limits.py       token buckets / window quotas + RateLimitMiddleware (429, Retry-After ms)
  faults.py       FaultState + FaultMiddleware (drops, delays, storms, malformed bodies)
  metrics.py      Prometheus registry, MetricsMiddleware, /metrics (GET+HEAD)
  feeds/          base contract, fixtures, synthetic, replay (+ L2 codec), redis
  matching/       orders (ids, wire), ledger (reserved accounting), execution, engine
  fills/          trade_through, queue, intensity, runner (side-by-side + golden hash)
  routes/         health, public, private_md (auth market data), private (orders), admin, faults
  fixtures/       seed data (README explains provenance)
tests/unit        TestClient suites; conformance against tests/fixtures (+ revx_client copies);
                  revx-client end-to-end over an in-process ASGI transport
tests/integration real uvicorn over TCP via the CLI (orders, 429, dropped connections, HEAD)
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
production interpreter (FreeBSD hosts); `.python-version` pins it for uv. The dev group depends
on the sibling checkout `../revx-client` (editable path source) for the conformance suite.

## License

Apache-2.0 — see `LICENSE`.
