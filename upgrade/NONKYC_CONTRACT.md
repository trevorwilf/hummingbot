# NonKYC exchange facts the connector work relies on

Recorded for the upgrade phases that change the NonKYC connector (HB-5.1 to HB-6.1) and the owner tools
(HB-6.3). Each fact is marked **observed** (seen on 2026-12-23 in a read-only check made from inside the
running stack's VPN network) or **unverified** (assumed from the connector's code or from earlier work, not
re-checked). A phase that depends on an unverified item must either avoid depending on it or say so in its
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

## Unverified

- Whether an order can expire or be removed by the exchange without a cancel request (no expiry field was
  seen; that is not proof that orders never expire).
- Order types beyond limit and market: post-only and other time-in-force values.
- The exact response to cancelling an order that is already filled, already cancelled or unknown.
- The exact response to creating an order whose `userProvidedId` was already used.
- Whether the trade history endpoint can be filtered by order id and by start time, and its page size.
- Rate limits and the response returned when one is exceeded.
- Behaviour of the user websocket stream after a server-side disconnect: whether missed events are replayed.
- Whether fees are always charged in the quote asset on these pairs.

## Rules for work that touches the exchange

- Unit tests never contact the exchange. Live and smoke test modules are excluded from the gate by path.
- Any request to the exchange, public or authenticated, is made only from inside the stack's VPN network.
- Funded test orders are placed only by the owner tools of HB-6.3, within the owner's spending limit, and each
  one is written to a spend ledger before it is sent.
