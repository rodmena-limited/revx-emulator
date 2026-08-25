# revx-emulator v0.1 — EARS specification

Ticket: crypto-trader **#11** (`SPECS/0011-revx-emulator-v0.1.md` in the crypto-trader tracker);
this file is the emulator-side copy and is kept in sync with the ticket. Scope: everything the
v0 skeleton (`SPECS/0001`) deferred — authenticated market data, feeds, matching, fill models,
rate limits, faults, conformance, metrics. Venue facts below were measured on 2026-08-25.

## Ubiquitous

- U1. The emulator SHALL never open a connection to any Revolut host; feeds read Redis, tapes
  or a seeded generator only. (`tests/unit/test_feeds.py`, `grep -r revolut.com src/` → docstrings only)
- U2. Every source file under `src/`, `tests/`, `scripts/` SHALL be ≤ 500 lines. (`test_hygiene.py::test_no_source_file_over_hard_cap`)
- U3. Money SHALL be `Decimal` end to end and serialised as strings. (`test_orders.py`, `test_auth.py::test_valid_signature_returns_balances`)
- U4. Every timestamp the emulator emits or checks SHALL come from one venue clock (`VenueClock`). (`test_faults.py::test_clock_skew_moves_the_venue_clock`)

## Authentication (updates to SPECS/0001 A3)

- A3'. IF the signed timestamp is older than `now − 30 s` (measured: −30 s OK, −45 s → 409) THEN 409; IF newer than `now + 4.5 s` (measured: +4.5 s OK, +5 s → 409) THEN 409 `Request timestamp is in the future`. (`test_auth.py::test_stale_timestamp_409_at_boundary`, `::test_future_timestamp_409_at_boundary`)

## Authenticated market data (`/api/1.0`)

- M1. `GET /1.0/order-book/{symbol}?limit=` SHALL answer the abbreviated level shape `aid, anm, s, p, pc, pn, q, qc, qn, ve, no, ts, pdt` (`s` = `BUYI`/`SELL`, `no` a string), asks descending, and `metadata` = `{timestamp}` only. (`test_private_md.py::test_auth_book_is_abbreviated_without_region`, `test_auth_conformance.py::test_auth_order_book_byte_shape`)
- M1'. The authenticated book and tickers SHALL be served from the ACCOUNT ladder (`account_region`, measured UK: auth book == public `region=UK`), the very snapshot the engine matches on; a feed update tagged with another region SHALL move neither; a region without a tagged feed of its own SHALL mirror tagged updates rather than stay on fixture data. (`test_private_md.py::test_auth_market_data_is_the_account_ladder_the_engine_matches_on`, `test_feeds.py::test_replay_feed_drives_the_emulator`)
- M2. `GET /1.0/trades/all/{symbol}` SHALL answer rows `tdt, aid, anm, p, pc, pn, q, qc, qn, ve, pdt, vp, tid, s` (key order taken from the recording, compared order-sensitively) with `tid` = the 32-hex spelling of the public dashed id, `metadata` = `{timestamp, next_cursor}` (`""` on the last page), `start_date`/`end_date` as `[start, end)`, and a cursor equal to the venue's `base64("date=<ms>;id=<dashed id>")`. (`test_private_md.py::test_auth_trades_are_abbreviated_with_hex_ids_and_cursor`, `test_auth_conformance.py::test_auth_trades_byte_shape_and_cursor`, `::test_shape_is_order_sensitive`)
- M3. `GET /1.0/tickers?symbols=` SHALL answer the long ticker shape with `quote_volume_24h: ""` and NO `region`; the public endpoint SHALL add `region` per ROW and keep `metadata` = `{timestamp}` (recorded tickers_uk.json); an unknown symbol in `symbols=` SHALL be the recorded 400 `No such pair: X` on both. (`test_private_md.py::test_auth_tickers_have_no_region`, `test_public_conformance.py::test_tickers_are_consistent_with_book_and_tape`)
- M4. `GET /1.0/candles/{symbol}` SHALL enforce the 1000-candle cap, return flat candles for empty buckets after the first traded one (`volume` `"0.00000000"`), and roll 1-minute history at 30 days. (`test_private_md.py::test_auth_candles_limit_rule_and_flat_gaps`, `::test_one_minute_history_is_rolling_30_days`, `test_candles.py`)
- M5. A PUBLIC cursor walk with no `start_date` SHALL end after ~24 h of tape (measured on the public endpoint only; not applied to `/1.0/trades/all`); the public last partial page SHALL carry `next_cursor: ""`. (`test_private_md.py::test_public_cursor_walk_without_start_ends_after_24h`, `test_public_conformance.py::test_trades_pagination_is_continuous`)

## Feeds

- F1. `--feed fixtures` SHALL serve the static fixture books/tapes (v0 behaviour). (whole suite)
- F2. `--feed synthetic --seed N` SHALL produce a deterministic random walk: the same seed and the same clock steps SHALL yield identical books, prints and print ids. (`test_feeds.py::test_synthetic_feed_is_deterministic_and_well_formed`)
- F3. `--feed replay --replay-dir DIR` SHALL replay jsonl rows (L2 step-unit codec identical to crypto-trader `rows.py`, Redis `book_payload` rows, trade rows) and datashard tables (optional extra) in timestamp order at `--replay-speed`. (`test_feeds.py::test_l2_codec_round_trips_and_refuses_off_step_values`, `::test_replay_feed_follows_the_tape_clock`, `::test_replay_feed_drives_the_emulator`)
- F4. `--feed redis` SHALL read `ct:md:book:<SYM>`, `ct:stream:book:<SYM>` (field `j`, filtered by the live `run_id`), `ct:md:trades:<SYM>`, `ct:md:origin`, `ct:hb:recorder`; a missing last-value key SHALL serve nothing for that symbol; Redis errors SHALL be counted, never crash; WHEN the recorder restarts (new `run_id`, `seq` from 1) no update of the new run SHALL be skipped or dropped. (`test_feeds.py::test_redis_feed_reads_the_recorder_keys_and_streams`, `::test_redis_feed_follows_a_recorder_restart`, `::test_redis_feed_inside_the_app`)
- F5. `POST /_admin/feed` SHALL push a book and/or prints by hand; `POST /_admin/advance` SHALL pump once at venue time. (`test_feeds.py::test_manual_push_validates_and_applies`, `test_orders.py::test_resting_order_fills_from_pushed_prints_and_books`)

## Matching and order lifecycle

- E1. `POST /1.0/orders` SHALL answer `{"data": [{venue_order_id, client_order_id, state}], "metadata": {timestamp}}`; a post-only limit SHALL rest and reserve quote (bids) or base (asks). (`test_orders.py::test_post_only_rests_and_reserves_quote`)
- E2. WHEN a post-only limit would cross, the emulator SHALL reject it (ack `state=rejected`, or HTTP 400 `Post-only order would cross the book` with `post_only_reject_mode=http_400`) and reserve nothing. (`test_orders.py::test_post_only_that_would_cross_is_rejected`, `::test_post_only_cross_http_400_mode`)
- E3. `PUT /1.0/orders/{id}` SHALL return a NEW `venue_order_id`, set `previous_order_id` on the child and `replaced` on the parent; a replace whose child is rejected SHALL leave the parent resting. (`test_orders.py::test_replace_returns_new_id_and_links_parent`)
- E4. `DELETE /1.0/orders/{id}` and `DELETE /1.0/orders` SHALL cancel and release reservations, answering the `{"data": [ack]}` envelope (assumed, unrecorded); a non-open order SHALL be 400, an unknown one 404. (`test_orders.py::test_cancel_and_cancel_all_release_reservations`)
- E5. Market orders SHALL execute ioc against the displayed book at the 9 bps taker fee (fees on the order as `total_fee`, none on fill rows); limit orders without `post_only` SHALL take the crossing part and rest the remainder. (`test_orders.py::test_market_buy_takes_at_the_ask_with_taker_fee`, `::test_market_sell_and_quote_sized_buy`, `::test_allow_taker_limit_executes_the_crossing_part_and_rests_the_rest`)
- E6. Insufficient funds, sub-minimum notional, off-tick prices, unknown pairs, malformed bodies and unknown `order_configuration` keys (`time_in_force` cannot be set: limit = gtc, market = ioc) SHALL be 400 in the venue error shape. (`test_orders.py::test_validation_and_funds`, `::test_time_in_force_and_unknown_configuration_keys_are_refused`)
- E7. A duplicate `client_order_id` SHALL be 409 and consume a placement (`duplicate_client_order_id=reject`, default) or be accepted (`accept`). (`test_orders.py::test_duplicate_client_order_id`)
- E8. `orders/active`, `orders/historical` (cursor, `order_states`, `symbols`, `[start,end)`), `orders/{id}`, `orders/fills/{id}` and `trades/private/{symbol}` SHALL use the recorded page shapes (`next_cursor` `""` on the last page; key order as recorded). (`test_orders.py::test_historical_pagination_cursor`, `test_auth_conformance.py::test_empty_pages_are_byte_identical_modulo_timestamp`)
- E9. `venue_order_id` and trade ids SHALL be deterministic per engine seed. (`test_orders.py::test_ids_are_deterministic_per_seed`)
- E10. Balances SHALL conserve value: total = initial − bought + sold − fees, reservations fully consumed by taker fills. (`test_orders.py::test_allow_taker_limit_executes_the_crossing_part_and_rests_the_rest`)

## Fill models

- X1. (a) trade-through SHALL fill a resting order only when a print trades strictly through its price, for the print's quantity, best price first. (`test_fill_models.py::test_trade_through_needs_a_print_strictly_through`, `::test_trade_through_distributes_one_print_best_price_first`)
- X2. (b) queue + prints SHALL take the displayed quantity at placement as queue position, consume it with at-price prints, shrink it proportionally on displayed cancels, and fill through prints regardless. (`test_fill_models.py::test_queue_position_consumes_at_price_prints_first`, `::test_queue_shrinks_proportionally_on_cancels_and_through_prints_skip_it`)
- X3. (c) intensity λ(δ)=A·e^{−kδ} SHALL be seeded and distance-sensitive; crossed orders fill at once. (`test_fill_models.py::test_intensity_is_seeded_and_distance_sensitive`)
- X4. A book that crosses a resting price SHALL fill it in every model - a resting BID when the best ask is at/under it, a resting ASK when the best bid is at/over it - and a normal (non-crossing) book SHALL leave it alone. (`test_fill_models.py::test_crossing_book_fills_every_model[buy|sell]`, `test_orders.py::test_resting_sell_is_left_alone_by_a_normal_book_and_filled_when_a_bid_crosses`)
- X5. The three models SHALL run side by side, one active, reported with fill counts and hashes in `/_admin/state`. (`test_fill_models.py::test_runner_reports_models_side_by_side_and_hashes_the_active_sequence`, `test_orders.py::test_resting_order_fills_from_pushed_prints_and_books`)
- X6. Same feed + seed + request script SHALL yield the pinned golden hashes per model - the model's fill sequence AND the engine settlement digest (`fills_hash`: trade ids, fees, maker flags); another seed SHALL not. (`test_golden_hash.py::test_golden_hash_is_stable[trade_through|queue|intensity]`; re-pinned 2026-08-25 after the sell-side crossing fix)

## Rate limits

- L1. Public endpoints SHALL admit 1 request/s per endpoint (UK/EEA books share one bucket; `configuration/pairs` and `configuration/currencies` are separate, assumed) and refuse with 429, body `Rate limit exceeded`, `Retry-After` in ms; admission SHALL resume after the refill. (`test_limits.py::test_public_one_per_second_per_endpoint_books_share_regions`, `::test_configuration_endpoints_are_separate_public_buckets`, `test_limits_defaults.py::test_public_endpoint_at_defaults`)
- L2. Placement SHALL be 10/s AND 1,000/day (market orders count); the day window SHALL be `rolling` (default) or `utc`; at the real sizes the 1,001st placement SHALL be refused with `Retry-After` = ms until the first placement leaves the window / until UTC midnight and admitted exactly then. (`test_limits.py::test_placement_ten_per_second_and_day_quota_rolling`, `::test_day_quota_utc_resets_at_midnight`, `test_limits_defaults.py::test_placement_day_quota_at_defaults[rolling|utc]`)
- L3. Replace SHALL be 10/s (the 11th in a second refused, admitted after the refill) and, with `replace_counts_as_placement` (default on), spend a placement too; both switches SHALL be readable in `/_admin/state`. (`test_limits.py::test_replace_counts_as_placement_switch`, `::test_replace_bucket_refuses_and_resumes`, `test_limits_defaults.py::test_replace_at_defaults_spends_a_placement_too`)
- L4. Cancel SHALL be 100/s + 1,000/min; authenticated market data 100/s + 1,000/min with `/1.0/trades/private` costing one token per requested day (measured); the minute quotas SHALL refuse the 1,001st call inside the minute and admit again when the first event leaves the window; unauthenticated requests SHALL spend nothing. (`test_limits.py::test_cancel_and_auth_market_data_buckets`, `::test_minute_quotas_refuse_and_resume_over_http`, `::test_private_trades_cost_one_token_per_requested_day`, `::test_unauthenticated_requests_do_not_spend_tokens`, `test_limits_defaults.py::test_per_second_then_per_minute_quota_at_defaults[cancel|md_auth]`)
- L5. revx-client SHALL parse the 429 into `RateLimited(retry_after_ms)`. (`test_limits.py::_assert_429`, `test_auth_conformance.py::test_revx_client_drives_the_whole_surface`)

## Faults (`/_admin/faults`), each with an on/off test and a negative control

- T3'. `timeout_after_accept` SHALL count a hit (and decrement `remaining`) only when an order WAS accepted (2xx); unsigned or rejected POSTs SHALL leave it untouched. (`test_faults.py::test_timeout_after_accept_is_not_burnt_by_rejected_or_unsigned_posts`)
- T1 storm_429, T2 post_5xx, T3 timeout_after_accept (drop/delay), T4 malformed_body, T5 duplicate_fills, T6 out_of_order_fills, T7 clock_skew, T8 revoked_key (one key id only), T9 venue_down (dropped connections for a window), T10 post_only_race (next N post-only orders rejected). (`test_faults.py::test_storm_429`, `::test_post_5xx_creates_nothing`, `::test_timeout_after_accept_delay_mode_creates_the_order`, `::test_timeout_after_accept_drop_mode_closes_after_the_status_line`, `::test_drop_is_a_real_connection_close`, `::test_malformed_body_truncate_and_garbage`, `::test_duplicate_and_out_of_order_fills`, `::test_clock_skew_moves_the_venue_clock`, `::test_revoked_key_hits_one_key_only`, `::test_venue_down_window`, `::test_post_only_race_rejects_the_next_n`; wire effect: `tests/integration/test_live_server.py::test_dropped_connection_faults_over_real_tcp`)

## Conformance

- C1. The recorded authenticated fixtures (revx-client `tests/fixtures/auth_*.json`, copied under `tests/fixtures/revx_client/` and byte-checked against the recordings of the INSTALLED revx-client package - a missing checkout fails, never skips) SHALL be reproduced key-for-key, in key ORDER, and type-for-type when replayed through the emulator; revx-client SHALL parse every response unchanged. (`test_auth_conformance.py::*`)
- C2. revx-client (real Ed25519 signing, in-process ASGI transport) SHALL drive pairs, books, trades, tickers, candles, balances, place/get/replace/cancel/active/historical/private trades, and see `RateLimited`, `NotFound`, `BadRequest`, `Conflict`, `ClockSkew` where the emulator emits them. (`test_auth_conformance.py::test_revx_client_drives_the_whole_surface`, `::test_revx_client_sees_clock_skew_and_conflicts`)

## Health and metrics

- H1. `/healthz`, `/readyz`, `/metrics` SHALL answer HEAD with the same status and headers as GET and an empty body. (`test_metrics.py::test_head_equals_get`, `test_health.py`, integration `test_head_equals_get_over_real_http`, `test_metrics_head_equals_get_over_real_http`)
- H2. Prometheus SHALL export requests by route template/method/status, fills by model, 429s by bucket, bucket token gauges, open orders and active faults. (`test_metrics.py::test_requests_fills_and_buckets_are_exported`)

## Verification record (2026-08-25, after the review round)

`uv run ruff check src tests` exit 0 · `uv run ruff format --check` exit 0 · `uv run mypy` exit 0
(63 files) · `uv run pytest -q` 163 passed (9 integration) · `scripts/check_line_cap.py` ok ·
`scripts/check_secrets.sh` ok. Golden hashes pinned in `tests/unit/test_golden_hash.py`
(model: trade_through = queue `c51da917…8e6aa55b`, intensity `6b97962e…afbfadd8e`; engine
`fills_hash`: `e9af9ead…96a1dce8` / `0991bbaa…0516aed6` / `78088caf…5090fc56`). Mutations
caught by the new tests: minute quotas unwired, replace bucket never refusing, sell-side cross
inverted, fee zeroed, future tolerance 5 000 ms, timeout fault consumed early, redis seq not
reset on run change, auth book from default region, private-trades cost forced to 1.

## Deviations / assumptions (to be re-pinned when recordings exist)

- Post-only rejection body: not yet recorded (crypto-trader #18 records it); emulator answers an ack with `state=rejected` (switch `http_400`).
- Stale-timestamp message text (`Request timestamp is too old`) assumed; the 409 status is measured.
- Order object key set follows revx-client's `Order` model / venue docs; fill rows `tid/oid/p/q/s/im/tdt/pdt/aid/pc/qc/ve` (only the empty page is recorded).
- `venue_down` closes the TCP connection after the status line (uvicorn semantics) rather than refusing the connect: the listening socket stays up so `/_admin` remains reachable.
- Order reads and balances are not rate-limited (rule unmeasured); `configuration/pairs` and `configuration/currencies` are separate public buckets (only the UK/EEA book sharing is measured).
- `DELETE /1.0/orders/{id}` answers the `{"data": [ack]}` envelope (no cancel recording); unknown `order_configuration` keys are 400 with an assumed message text.
- The public trades endpoint's last partial page carries `next_cursor: ""`; the ~24 h cursor-only quirk is reproduced on the public endpoint only.
- A region without a tagged feed of its own mirrors the other region's tagged updates (the venue keeps two books; which one an untagged recorder row belongs to is unrecorded).
