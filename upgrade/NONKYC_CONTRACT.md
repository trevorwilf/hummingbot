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

## Unverified

- Whether an order can expire or be removed by the exchange without a cancel request (no expiry field was
  seen; that is not proof that orders never expire).
- Order types beyond limit and market: post-only and other time-in-force values.
- The exact response to cancelling an order that is already filled, already cancelled or unknown.
- The exact response to creating an order whose `userProvidedId` was already used.
- Whether the response to creating an order repeats its `userProvidedId`. The connector does not compare it.
- The unit of the quantity of a market buy: base or quote asset.
- Whether the trade history endpoint can be filtered by order id.
- Rate limits and the response returned when one is exceeded.
- Behaviour of the user websocket stream after a server-side disconnect: whether missed events are replayed.
- Whether fees are always charged in the quote asset on these pairs. The 500 rows of 2026-12-24 had no alternate
  fee asset, which is no proof.

## Rules for work that touches the exchange

- Unit tests never contact the exchange. Live and smoke test modules are excluded from the gate by path.
- Any request to the exchange, public or authenticated, is made only from inside the stack's VPN network.
- Funded test orders are placed only by the owner tools of HB-6.3, within the owner's spending limit, and each
  one is written to a spend ledger before it is sent.
