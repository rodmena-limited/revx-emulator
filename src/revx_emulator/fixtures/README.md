# Seed fixtures

Recorded from the real venue on 2026-08-25 ~00:50 UTC with `curl` against
`https://revx.revolut.com/api/` (public endpoints only). Files are byte-for-byte
what the venue sent — compact JSON, insertion-ordered keys, prices as strings.

| File | Endpoint | Status |
|---|---|---|
| `pairs.json` | `GET /1.0/public/configuration/pairs` | verbatim (453 pairs) |
| `order_book_BTC-USD.json` | `GET /2.0/public/order-book/BTC-USD?limit=25` | verbatim; `metadata.region` was `EEA` (seeds both regions) |
| `order_book_ETH-USD.json` | `GET /2.0/public/order-book/ETH-USD?limit=25` | verbatim; asks DESCENDING as sent |
| `trades_BTC-USD.json` | `GET /1.0/public/trades/all?symbol=BTC-USD&limit=200` | verbatim, newest first |
| `trades_ETH-USD.json` | `GET /1.0/public/trades/all?symbol=ETH-USD&limit=200` | verbatim |
| `errors/candles_window_limit.json` | `GET /1.0/public/candles/BTC-USD` with a >1000-candle window | verbatim 400 body |
| `errors/no_such_pair.json` | `GET /1.0/public/tickers?symbols=ETH-BTC` | verbatim 400 body |
| `currencies.json` | `GET /1.0/public/configuration/currencies` | **synthesised** from `pairs.json` using the shape in the venue's TypeScript client (`symbol,name,scale,asset_type,status`); replace with a recording |

Tickers and candle *rows* have no recorded sample yet: their shapes follow the
venue's documentation / official TypeScript client and are synthesised at request
time from these books and tapes (see `tickers.py`, `candles.py`).

To point the emulator at a different set (e.g. UK-region books), copy this layout
into a directory and run `revx-emulator serve --fixtures DIR`. A book file named
`order_book_BTC-USD_UK.json` seeds only the UK region.
