# NonKYC exchange facts the connector work relies on

Recorded for the upgrade phases that change the NonKYC connector (HB-5.1 to HB-6.1) and the owner tools
(HB-6.3). Each fact is marked **observed** (seen on the date of its section in a read-only check made by the
operator; the one of 2026-12-23 was made from inside the running stack's VPN network) or **unverified** (assumed
from the connector's code or from earlier work, not re-checked). A phase that depends on an unverified item must either avoid depending on it or say so in its
report. No key, account name, address or balance appears here, and none may be added.

## Observed on 2026-12-23

- The public API answers and lists 325 markets.
- The four pairs the live bot trades (XMR-USDT, DASH-USDT, SUN-USDT, BELLS-USDT) are active and not paused.
- Minimum order value is 1 USDT on each of the four pairs. No minimum quantity is set on any of them.
- Decimals, price then quantity: XMR-USDT 2 and 4; DASH-USDT 3 and 4; SUN-USDT 6 and 2; BELLS-USDT 6 and 2.
- XMR-USDT and SUN-USDT are flagged as allowing market orders. The flag was not read for the other two.
- An authenticated read is accepted with the signing scheme the connector uses: an HMAC-SHA256 over the key
  id, the full request URL and a millisecond nonce, sent in three request headers.
- An open-order record has exactly these fields: `executedQuantity`, `id`, `isActive`, `price`, `quantity`,
  `side`, `status`, `symbol`, `timestamp`, `updatedAt`, `userProvidedId`. There is no expiry field.
- Client order ids placed by the bot start with `HBOT-` and come back in `userProvidedId`.

## Observed on 2026-12-24

Trades, `GET /account/trades`:

- It answers for the whole account, newest first.
- It returns 80 rows by default and 500 at most, also when more are asked for.
- `limit` and `skip` page by rows, without gaps or overlap while no new trade arrives. A new trade goes to the
  top and pushes the others down, so the next page can repeat rows.
- `since` filters by time and is in milliseconds.
- Every row has `id`, `orderid`, `market`, `side`, `triggeredBy`, `price`, `quantity`, `fee`, `timestamp` and the
  two alternate fee fields. In the last 500 rows no alternate fee asset was used.
- Of 257 orders in 500 trades, 96 filled in more than one trade, one of them in 47 trades.

Orders:

- `GET /account/orders` returns 80 rows by default, newest first. For a limit of 1000 it returned 800 rows.
- Its `skip` does not page. It is taken off inside `limit`: limit 5 with skip 5 returns nothing although 12 orders
  exist. Ask once with a large limit, and treat an answer as long as the limit as possibly incomplete.
- `GET /getorder/ID` accepts the exchange's id and the client order id. For an id it does not know it answers HTTP
  400 with code 20002 and "Order not found". The answer is the same whether the order never existed or cannot be
  found.
- Status texts seen: `Active`, `Filled`, `Cancelled`. An order has `executedQuantity`, `remainQuantity`,
  `isActive`, `userProvidedId` and no expiry field.

## The published description of 2026-12-04, read and tried on 2026-12-24

NonKYC published a new description of its API on 2026-12-04 (`https://api.nonkyc.io/openapi.json`, version 1.5.0, and `/wsapi.json`). The base address and
version `v2` are the same, and every endpoint and message this connector uses is still in it. **Tried** means that the operator also saw it live, read-only.

One order, `GET /getorderwithtrades/ID` (**tried**):

- `ID` is the exchange's id or the client order id. Both gave the same answer.
- The answer is the order (`id`, `userProvidedId`, `market` with `id` and `symbol`, `side`, `type`, `price`, `quantity`, `executedQuantity`, `remainQuantity`, `status`, `isActive`,
  `createdAt`, `updatedAt`) plus `trades`, a list of **all** its trades: `id`, `side`, `triggeredBy`, `price`, `quantity`, `fee`, `totalWithFee`, `alternateFeeAsset`,
  `alternateFee`, `createdAt`, `updatedAt`. An order with 47 trades came back with 47, their sum was `executedQuantity`. Do not rely on their order.
- The trade ids, quantities and fees are the same as in `/account/trades`; `createdAt` there is its `timestamp`.
- An unknown id gets HTTP 400 with code 20002, as from `/getorder`.

Creating an order, `POST /createorder`: `userProvidedId` is "your unique order id". Error codes: 400 (bad request), 2001 (market not found), 10001 (invalid or missing
parameter), 20001 (insufficient funds), 403 (not allowed for this key or account), 1002 and HTTP 401 (not authorized), 1034 (key temporarily blocked), 429 (too many requests),
503 (temporarily unavailable). `error.message` is not to be parsed. For the same request over the WebSocket the description says of 500 and 504 "check your orders before
retrying". With `strictValidate` true the exchange rejects excess decimals; without it, it cuts them off.

Cancelling, `POST /cancelorder`: by exchange id or client order id; answer `success` and `id`. Codes 400, 20002 ("order not found or not cancellable yet"), 20004, 429, 1002, 1034.
The connector takes no answer to it for the end of an order (HB-5.3): it asks for the order, and only the status `Cancelled` with its fills recorded counts. Code 20002 confirms nothing.

Reading lists: `/account/orders` returns only active orders unless `status` says `filled`, `cancelled` or `all` (**tried**); `limit` goes up to 3000 (**tried**; the account's 813 orders came in one
answer). Its `skip` still does not page cleanly (**tried**). The connector asks for the active orders with `limit` 3000 everywhere, and takes a list of that length as possibly incomplete. `/account/trades` has `limit` up to 500, and `type` is `spot` by default.

Fees: `GET /tradingfees` returns `makerFee` and `takerFee` in percent (**tried**: 0.2 and 0.2, exactly what 239 trades had paid).

Limits: HTTP 429, wait for `Retry-After` when it is sent. "A key that keeps sending invalid requests can be blocked for a while" (code 1034).

Order book over the WebSocket: drop updates with a sequence not above the snapshot's. **The first kept update may skip numbers**; after it the sequence grows by one. On a later gap, or a
lower sequence, subscribe again. The snapshot's `sequence` comes as text (**tried**). In eight short looks the first update was always the next number (**tried**).

Reports: `report` has `reportType` `new`, `trade`, `update` or `cancelled`, and for a trade `tradeId`, `tradePrice`, `tradeQuantity`, `tradeFee` (in the quote asset) and `tradeTime`. The answer to
`subscribeReports` is `activeOrders` with the open orders. `subscribeBalances`, `currentBalances` and `balanceUpdate` are documented now. After a reconnect, log in and subscribe again.
Login errors: 10001, 1004, 1002, 1034, 1029 (too many attempts), 503.

## Unverified

- Whether an order can expire or be removed by the exchange without a cancel request (no expiry field was
  seen; that is not proof that orders never expire).
- Order types beyond limit and market: post-only and other time-in-force values. The connector refuses post-only orders.
- The exact response to cancelling an order that is already filled or already cancelled. The description has code 20002 for
  one that is "not found or not cancellable yet". The connector does not depend on it, see above.
- What `POST /cancelallorders` answers, and whether it lists the orders it has cancelled. The connector sends it only in its
  orphan mode, and asks for each of its own orders afterwards.
- The exact response to creating an order whose `userProvidedId` was already used.
- Whether the response to creating an order repeats its `userProvidedId`. The connector does not compare it.
- The unit of the quantity of a market buy: base or quote asset. Until it is verified, the connector refuses market buys unless
  its setting `allow_market_buys` is on. It is off by default.
- The numbers of the rate limits. The responses are published (HTTP 429 with `Retry-After`, code 1034), but neither was seen
  live, and neither was the form of `Retry-After`. The connector takes seconds and a date.
- How long a key stays blocked after code 1034. The five minutes of the connector are the owner's.
- The form of `tradeTime` in a trade report: a number of milliseconds, of seconds, or a text. The connector does not use it. It
  takes `updatedAt` of the report as the time of the fill, as before.
- Behaviour of the user websocket stream after a server-side disconnect: whether missed events are replayed. The connector does
  not count on it (HB-5.4): it asks for the balances and the active orders, and allows no new order until it has both and the
  stream is subscribed again. If the list of open orders that comes with the new subscription is without an order of the bot,
  it asks for both once more.
- Whether fees are always charged in the quote asset on these pairs. The 500 rows of 2026-12-24 had no alternate
  fee asset, which is no proof.

## Rules for work that touches the exchange

- Unit tests never contact the exchange. Live and smoke test modules are excluded from the gate by path.
- Any request to the exchange, public or authenticated, is made only from inside the stack's VPN network.
- Funded test orders are placed only by the owner tools of HB-6.3, within the owner's spending limit, and each
  one is written to a spend ledger before it is sent.
