# NonKYC.io Exchange Connector

Hummingbot connector for [NonKYC.io](https://nonkyc.io), a non-custodial
centralized exchange. This connector supports spot trading via REST + WebSocket
APIs using HMAC-SHA256 authentication.

## Architecture

| File | Purpose |
|------|---------|
| `nonkyc_exchange.py` | Main connector: order lifecycle, balances, fill polling |
| `nonkyc_auth.py` | HMAC-SHA256 auth for REST (headers) and WS (login message) |
| `nonkyc_api_order_book_data_source.py` | Public WS: order book snapshots/diffs, trade stream |
| `nonkyc_api_user_stream_data_source.py` | Private WS: order reports, balance updates |
| `nonkyc_order_book.py` | Order book message parsing (snapshot, diff, trade) |
| `nonkyc_constants.py` | API endpoints, WS methods, rate limits, order states |
| `nonkyc_utils.py` | Config map, fee schema, symbol validation |
| `nonkyc_web_utils.py` | URL builders, API factory, server time |

Rate oracle source: `hummingbot/core/rate_oracle/sources/nonkyc_rate_source.py`

## NonKYC-Specific Patterns

### Symbol Format
- **Exchange native**: `BTC/USDT` (slash-separated)
- **Hummingbot internal**: `BTC-USDT` (dash-separated)
- Mapping is handled by `_initialize_trading_pair_symbols_from_exchange_info`

### Authentication
- **REST**: HMAC-SHA256 via headers `X-API-KEY`, `X-API-NONCE`, `X-API-SIGN`
  - GET: `sign(apiKey + fullURL + nonce)` (params sorted for canonical form)
  - POST: `sign(apiKey + url + minifiedJSON + nonce)` (body = what was signed)
- **WebSocket**: JSON-RPC 2.0 `login` method with `pKey`, `nonce`, `signature`

### WebSocket Protocol
- JSON-RPC 2.0 over `wss://ws.nonkyc.io`
- All requests include `"id"` field for request-response correlation
- Server sends `snapshotOrderbook` (full) then `updateOrderbook` (incremental diffs)
- Sequence numbers for gap detection (string in REST, int in WS -- both handled)
- Auth: send `login`, wait for `{"result": true}`, then subscribe to private channels

### Order Types
- NonKYC supports `limit` and `market` only
- **LIMIT_MAKER is NOT supported** -- NonKYC has no native post-only/maker-only order type.
  Attempting LIMIT_MAKER raises `ValueError`. Use `OrderType.LIMIT` instead, but note that
  limit orders on NonKYC may cross the spread and take liquidity.
- **A market buy is refused** before anything is sent: nobody has verified whether NonKYC takes its quantity in the
  base or in the quote asset. The constructor argument `allow_market_buys=True` permits it. It is not in the
  connector config, because a build without the field could not read that file any more. Market sells work.
- Maker/taker classification uses the `triggeredBy` field from trade history

### Cancelling
- After every cancellation the order itself is asked for (`/getorderwithtrades`), whatever the answer to the
  cancellation says. The order ends as cancelled only once the exchange calls it cancelled and its fills are recorded.
  Until then it stays open, and the status poll asks again
- `cancel_all()` returns one result for each tracked order, and `success` only for a confirmed cancellation
- The list of active orders is read with a limit of 3000. A list as long as that may be incomplete, and the log says so

### Private WebSocket Methods
- `subscribeReports` -- order lifecycle events
- `subscribeBalances` -- real-time balance updates (the connector falls back to REST balance polling if
  they are unavailable)

Both are in the description of the API that NonKYC published on 2026-12-04.

### Balance Fields
- `available` = free for new orders
- `held` = locked in open orders
- `pending` = unconfirmed deposits/withdrawals (excluded from trading balance)

### Fee System
- Default: 0.15% maker, 0.15% taker (from `nonkyc_utils.DEFAULT_FEES`)
- The rates of the account come from `GET /tradingfees` (in percent) via `_update_trading_fees`. If that fails,
  the last known rates stay, or the defaults if there are none yet
- Supports `alternateFeeAsset` for future fee-token discounts

### Rate Limits
- **Estimated values** -- NonKYC publishes no numbers
- After HTTP 429 the requests wait as long as `Retry-After` says. After code 1034 (the key is blocked for a
  while) only cancellations are sent for five minutes, and one request per minute for the status of an order
- See `nonkyc_constants.py` for tuning guidance

## Known Limitations

1. **No post-only orders**: LIMIT_MAKER is not supported; raises ValueError
2. **Estimated rate limits**: Not exchange-sourced; may need tuning for high-frequency strategies
3. **Single domain**: `DEFAULT_DOMAIN` is a compatibility placeholder, not used in URLs
4. **Cancel by symbol required**: `/cancelallorders` requires a `symbol` parameter.
   When `cancel_all_orders_on_exchange(None)` is called, it fans out across all pairs with active orders.
   It cancels the orders of everybody on the account, so it is refused unless `cancel_exchange_orphans` is on (see 7).
5. **No native stop-loss/take-profit**: Only `limit` and `market` order types. An executor that closes a short
   position with a market order needs a market buy, which is refused by default
6. **Order book recovery**: On sequence gap detection, the connector forces a WebSocket disconnect
   to trigger clean reconnect via `listen_for_subscriptions()`. Stream generation tracking ensures
   stale diffs from the old connection are discarded. Message queues are drained on interruption.
7. **Shared-account safety**: By default, `cancel_all()` only cancels orders tracked by this bot instance.
   With the constructor argument `cancel_exchange_orphans=True` it also detects and cancels orphaned orders from
   other sessions sharing the same API key. Only enable with a dedicated API key. The field of the same name in
   the connector config does not reach the constructor of a trading connector.

## Running Tests

### Unit tests (offline, no API keys needed)
```bash
pytest test/hummingbot/connector/exchange/nonkyc/ -v
```

### Live API validation (uses real endpoints + optionally API keys)
```bash
# Set keys for authenticated tests (optional -- unauthenticated tests still run)
export NONKYC_API_KEY="your_key"
export NONKYC_API_SECRET="your_secret"

python test/hummingbot/connector/exchange/nonkyc/test_nonkyc_live_api.py
```

### Auth-only smoke test
```bash
python test/hummingbot/connector/exchange/nonkyc/nonkyc_auth_test.py
```

## Phase History

| Phase | What was built |
|-------|---------------|
| 1 | Base connector: REST, WS skeleton, auth, symbol mapping |
| 2 | Order book data source: snapshot + diff, trade stream |
| 3 | User stream: WS auth, order/balance events, fill polling |
| 4 | Paper trading integration |
| 5A | LIMIT_MAKER mapping, Decimal precision, cancel_all endpoint |
| 5B | WS auth timeout/retry, unsubscribe, defensive parsing |
| 5C | Dynamic fee system from trade history |
| 5D | Crash recovery: batch cancel, orphan detection |
| 6 | Rate oracle source |
| 7A | Auth hardening: POST minify, GET param sort, fee token, etc. |
| 7B | WS JSON-RPC id compliance, code quality, documentation |
| 8 | Expert review fixes: LIMIT_MAKER removal, safe symbol parsing, cancel fan-out, resync hardening |
