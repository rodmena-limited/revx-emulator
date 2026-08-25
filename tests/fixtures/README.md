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

There is no recorded *successful* tickers or candles response yet.
