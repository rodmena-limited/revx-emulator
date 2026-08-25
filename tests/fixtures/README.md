# Recorded venue responses (test oracles)

Verbatim `curl` output from `https://revx.revolut.com/api/` on 2026-08-25 ~00:50 UTC,
original file names kept from the discovery session. These are the counterparty's
bytes — tests compare the emulator's output against them, never against the emulator's
own serialisation.

| File | What it actually is |
|---|---|
| `pairs.json` | `GET /1.0/public/configuration/pairs` — 453 pairs |
| `ob_btc.json`, `ob_eth.json` | `GET /2.0/public/order-book/{BTC,ETH}-USD?limit=25` (region omitted → `EEA`) |
| `trades_btc.json`, `trades_eth.json` | `GET /1.0/public/trades/all?symbol=…&limit=200`, with `metadata.next_cursor` |
| `tickers.json` | **an error body**: `GET /1.0/public/tickers?symbols=ETH-BTC` → 400 `No such pair: ETH-BTC` |
| `candles_btc.json` | **an error body**: candles window > 1000 → 400 `Lookup window interval exceeds the limit of 1000 candles` |

## `revx_client/` — the authenticated recordings (read-only key, 2026-08-25 ~04:50 UTC)

Byte-for-byte copies of `revx-client/tests/fixtures/` (the sibling checkout);
`tests/unit/test_auth_conformance.py::test_copies_match_the_sibling_checkout` fails if they drift.

| File | Endpoint |
|---|---|
| `auth_order_book.json` | `GET /1.0/order-book/BTC-USD?limit=3` — abbreviated levels, no region |
| `auth_trades.json` | `GET /1.0/trades/all/BTC-USD?limit=5` — abbreviated rows, 32-hex `tid`, cursor |
| `auth_tickers.json` | `GET /1.0/tickers?symbols=ETH-USD,BTC-USD` — long rows, `quote_volume_24h: ""`, no region |
| `auth_candles.json` | `GET /1.0/candles/BTC-USD?interval=1` — flat candle for the empty bucket |
| `auth_orders_active.json`, `auth_orders_historical.json`, `auth_private_trades.json` | the EMPTY pages: `next_cursor: ""` (note the differing key order) |
| `tickers_uk.json`, `tickers_eea.json` | public tickers with `region` echoed |
