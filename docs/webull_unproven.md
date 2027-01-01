# Webull: what only a real account can prove

The connector `webull` was written from the public documentation (https://developer.webull.com/apis/docs/, read on 2026-12-26). W-16 includes a read-only observation from a real account. Automated tests use a local stand-in, which can share mistakes in the documentation.

This file lists what is assumed, what happens if it is wrong, and how the owner can check it.

## Where the documentation contradicts itself

| Subject | What it says | What the connector does |
|---|---|---|
| Preview and change of an order | Both pages exclude crypto, other pages describe them for all orders. | It uses neither. An order is changed by cancelling it and placing a new one. |
| Signature | The header tables of the reference pages list the app secret as a header and SHA1 as the default. The signing guide forbids both. | It follows the guide: HMAC-SHA256, and the secret is never sent. |
| Category of a coin | The answer about the instruments shows `US_CRYPTO` in its example and `US_STOCK` in its list of values. | It accepts `US_CRYPTO` only. |
| Limit for prices | The page of the snapshots says 1 request per second, the table of all limits says 300 per minute. | It takes the lower one and stays below it: 1 request in 2 seconds. |
| Stream for crypto | The streaming guide lists crypto, the schema for subscribing does not. | It opens no stream and asks for everything. |

## Rules for the checks

- The owner does each check, and only after live tests have been allowed.
- No check risks more than 5 USD.
- Orders are limit buys far below the market, and are cancelled afterwards, unless the check says otherwise.
- The app key, the app secret and the token go into the encrypted settings of the bot and nowhere else.
- The account id is never entered or saved. The connector finds it itself and keeps it in memory only. There is no setting for it, and a settings file that has one cannot be loaded.
- A result is noted without any of these four.
- One app key is used by one bot only. Webull counts the requests per key, and each bot counts only its own.
- In the stack without a VPN, Webull can be reached only after the owner has allowed it at the gate. That is a decision of its own, and nothing here makes it.

`hbot connect webull` asks for the key, the secret, the token, the spending start time and the USD limit, in that order.
An empty key or secret is refused. Leave the token empty without two-factor authentication. The last two settings are
not secret. With `--keys-stdin` supply all five fields. For the usual cash rules and no token, include
`"webull_access_token": ""`, `"webull_spending_limit_since": ""` and `"webull_spending_limit_usd": 0`.
A positive limit needs a start time with a time zone. Older saved files without these last two fields use the cash rules.

A strategy that needs prices of Webull without trading there gets none, because the connector that `MarketDataProvider` makes for prices only does not get the keys and sends nothing.

## The checks

### W-1 The access token

**Assumed:** Without two-factor authentication no token is needed. With it, the owner makes a token outside the bot, confirms it in the app and enters it as `webull_access_token`. It becomes invalid after 15 days without a call. The connector never makes or renews one.

**If it is wrong:** Webull answers with HTTP 401. The connector waits for a successful balance read before sending new orders. HTTP 401 or 403 on a cancel blocks new orders until Webull accepts a cancel or the bot is started again. Check the token, key, secret, permissions and computer clock.

**How to check:** Start the bot without an order and let it read `/trading/accounts/list`. A good answer proves the signature too.

### W-2 Exactly one crypto account

**Assumed:** The list of accounts has exactly one with the `account_class` `CRYPTO`.

**If it is wrong:** The connector does not start. The log says so once, with the number of crypto accounts that Webull lists.

**How to check:** The same request as in W-1. Count the entries with `CRYPTO`.

### W-3 The trading rules

**Assumed:** A coin can be traded if its category is `US_CRYPTO`, its status is `OC`, its currency is `USD` and its symbol ends in `USD`. The fields `lot_size`, `price_step`, `min_trade_qty`, `max_trade_qty`, `min_trade_amt` and `max_trade_amt` mean what their names say. An order has to be worth at least 2 USD, or `min_trade_amt` if that is more.

**If it is wrong:** A coin with another category, status, currency or ending is left out without a message. One with a missing or unusable number gets no rule, and a warning says how many there are. A wrong step or minimum leads to orders that Webull refuses.

**How to check:** Read `/trading/instruments/crypto/profiles/list` and compare BTC and one small coin with the app: the smallest amount, the price step, and whether the coin can be traded.

### W-4 The prices

**Assumed:** One request gives the prices of up to 20 coins. Each snapshot gives the amounts at the best prices too, in `bid_size` and `ask_size`. `quote_time` is the time of the quote in milliseconds. It moves on even when a coin is quiet.

**If it is wrong:** If either amount is missing or zero, the bot uses neither price from that snapshot. It also drops a snapshot if `quote_time` is more than 60 seconds away from the clock of the computer. So a quiet coin can lose its price. If a coin is missing or has no good snapshot, its last good price lasts at most 15 seconds from the request that brought it. Then the book is empty and the bot refuses new orders for that pair before sending them. One warning in the log names the pair without saying which of these causes it was.

**How to check:** Two checks, both with `/market-data/crypto/snapshots/list` and never more than one request in 2 seconds.

1. Ask for nine coins in one request, and for the same nine once more after 10 seconds. Check all nine in both answers for `bid`, `ask`, `bid_size`, `ask_size` and `quote_time`. Both amounts must be above zero. This checks nine coins in one request. It leaves 20 unproven.
2. Read BTC and one quiet coin for ten minutes. Compare the prices with the app and `quote_time` with the clock.

### W-5 The height of the fee

**Assumed:** 1 percent, for maker and taker. This is an estimate, because Webull publishes no figure for crypto.

**If it is wrong:** A fill whose fee Webull does not name is booked with a wrong fee. It is marked `rest_poll (fee estimated)`. If the real fee is higher, profits look too good and a buy can cost more than the bot has set aside for it.

**How to check:** With the purchase of W-10: divide the fee by the value of the fill. Then correct `DEFAULT_FEES` in `webull_utils.py`.

In `conf_fee_overrides.yml` only `webull_maker_percent_fee` and `webull_taker_percent_fee` may be filled in. They change what the bot expects, not how a fill without a named fee is booked. With a value in one of the other four the connector cannot be created, and the error says why.

### W-6 Placing an order

**Assumed:** Webull accepts the body of the documented example with `time_in_force` `GTC`. The documentation allows `DAY` and `GTC` for a limit order, and says that `GTC` typically ends after up to 60 days. HTTP 200 with an `order_id` is only the first check: the order can still end as `FAILED`.

**If it is wrong:** Only HTTP 429, and HTTP 417 with `OPENAPI_NO_NIGHT_TRADING_TIME` or `TRADING_SESSION_MUST_BE_CORE`, end the order at once as failed. With any other refusal, and with a good answer without a usable `order_id`, nobody knows whether Webull has the order. It stays open with its money set aside, it is looked up, and it is never sent again. So if Webull refuses in another way than expected, money stays blocked for about ten minutes, or for longer: see W-8.

**How to check:** One limit buy worth about 3 USD, far below the market. Look at it in the app and then cancel it. If it is refused, note the HTTP status and the code from the log.

### W-7 The lookup of one order

**Assumed:** `/trading/orders/get` finds an order by its `client_order_id` a few seconds after it was placed.

**If it is wrong:** The order stays open with its money set aside until Webull shows it. If that took longer than about ten minutes, a real order could be called failed although it exists. W-8 says what that takes. It also names two cases in which this can happen to an order that Webull has shown before.

**How to check:** Read the order of W-6 right after it was placed, and note how long it takes until it is found.

### W-8 The answer for an order that does not exist

**Assumed:** It is HTTP 417 with the code `OPENAPI_PARAM_ERR` and exactly the text `Order not present.` Nothing else counts as that answer.

An order ends as failed by it only if all of this is true:

1. The answer has come three times in a row, with at least 150 seconds between two of them.
2. The first one came at least 5 minutes after the order was sent, or after the start if the order is from before a restart.
3. The last one came at least 5 minutes after the first one.
4. The bot knows of no sign that Webull has the order. A sign is a saved order id of Webull, a booked fill, or, since the start of the bot, a report about this order or an answer to its cancel that has a usable order id of Webull.
5. The same question has found another order since the start.

So an order that exists can still end as failed here, although Webull has shown it before, in two cases:

- **After a restart.** A report that can be used brings the order id, which is saved. But a report that cannot be used, and an answer to a cancel, are only remembered until the bot stops. After a restart they do not count any more.
- **If only the list of the open orders shows it.** That list is no sign, whoever has read it. The order can end as failed here while the list and the app show it as open.

If the log says that an order has failed because the exchange does not know it, look into the app at once whether it is there. If it is, cancel it there: the bot does not follow it any more.

**If it is wrong:** With another code or text an order that Webull never had does not end by itself. It stays open with its money set aside, warnings name it, and the status passes count as incomplete.

**How to check:** Ask for a made-up `client_order_id` and compare status, code and text. The owner can also decide that no order may ever end in this way.

### W-9 Cancelling

**Assumed:** A good answer to a cancel says only that Webull has accepted it. The order has ended when a read shows `CANCELLED`. An order that has expired is shown as `CANCELLED` too. The documentation does not say what the cancel of an order that has already ended is answered.

**If it is wrong:** The order stays open here until a read shows its end. An error at the cancel of an order that has already ended is a warning in the log, and the next pass shows what has become of it.

**How to check:** Cancel the order of W-6, read it at once and again after a few seconds, and then cancel it a second time. Note both answers.

### W-10 Fills and fees

**Assumed:** `filled_quantity` is the running total of an order and `filled_price` the average price of all its fills. If Webull omits `filled_quantity`, only `FILLED` with a valid `filled_price` and a `total_quantity` equal to the order amount proves a full fill. The fee so far is `actual_commission` together with the `actual_value` of all fees. The connector rounds these numbers only behind the 18th decimal place.

**If it is wrong:** Amounts, prices or fees are booked wrongly. If one part of the fee is missing, the fill is booked with the estimate of W-5. If Webull shows a fee of zero first and the real one later, the fill is booked with zero. The next fill of the same order makes up for it. After the last one nothing does, and mostly nothing says so: an order that has filled completely ends with the report of its last fill, and the bot does not ask for it again. There is a warning with the missing amount only if the end comes in a later report than the last fill and that report has the higher fee, for example after a cancel. So a log without a warning does not prove that the fees are right. A fill that is reported after the end of its order is not booked. If such a report still arrives, one error names it.

**How to check:** One limit buy at the market, worth 2 to 5 USD. **This is a real purchase.** Read the order right after it has filled, then again after one minute and after ten, also if the log is clean: the bot does not do this by itself. Note when the fees appear and whether they change, and compare amount, price and fee with the app and with what the bot has booked. Because of W-11 the bot does not sell all of this coin again. The app may.

### W-11 What has to stay of a coin

**Assumed:** After a sell, coins worth at least 2 USD have to be left, also if everything is to be sold. The connector keeps back 2.25 USD of each coin at the best bid, rounded up to the step of the amount, and refuses to send a sell that would leave less.

**If it is wrong:** If Webull allows more, about 2.25 USD of each coin lie idle. If it asks for more, it refuses sells: see W-6.

**How to check:** In the app first: try to sell all of a small position. By the interface only after the owner has said yes to that once more. The limit is loosened only after this check.

### W-12 The amount of a coin

**Assumed:** `quantity` in the positions is everything that the account has, also what is in open sells. The connector subtracts its own open sells itself.

**If it is wrong:** Open sells are subtracted twice. The available amount is too low, and the connector refuses sells that would be possible.

**How to check:** With coins worth at least 4 USD, for example those of W-10, place a limit sell for a third of them at twice the market price. So the order is worth more than 2 USD, and enough stays for W-11. Read `/trading/assets/positions/list` before and after, and then cancel the sell.

### W-13 The list of open orders

**Assumed:** `/trading/orders/open-orders/list` has the open orders of all pairs, and only its last page has no `pagination_key`. The documentation says that it can be behind. Assumed is that this takes seconds only.

**If it is wrong:** Nothing happens to an order. The list decides nothing about one. It is read only when the API asks before a bot is retired whether anything is still open. All pages have to come within 5 seconds, at one request in 2 seconds, so more than about three pages are an error and never a part of the list. But if Webull leaves an order out, or shows a new one only after minutes, the bot could be retired with that order still open. If a cancelled order stays in the list, the bot looks as if something were still open.

**How to check:** With the order of W-6, one request in 2 seconds and no more, because that is the budget of the connector:

1. Read the list from right before the order is placed until the list shows it. Note how long that took, and compare the list with the app.
2. Read it again from right before the cancel until the order is gone from the list. Note how long that took too.

End each of the two after ten minutes at the latest, and note that as the result. Look into the app before a bot is retired, whatever comes out.

## Found while the connector was written

These checks cover the balance, order refusals and the optional spending limit.

### W-14 The available money

**Assumed:** `frozen_amount` and `buying_power` both take open buys into account. With the spending limit off, available is the lower of `cash_balance` less `frozen_amount` and `buying_power`. If Webull omits `frozen_amount`, the connector infers it from cash less buying power. If Webull omits cash or buying power, the connector updates positions, keeps the previous USD amounts and holds, and blocks buys until a complete read.

**If it is wrong:** The available money is too high while a buy is open, and Webull refuses the next one: see W-6.

**How to check:** Read `/trading/assets/balances/get` before the order of W-6, while it is open, and after its cancel.

### W-15 The refusals that count as proof

**Assumed:** With HTTP 429, and with the two codes of W-6, Webull has not placed the order.

**If it is wrong:** The bot reports an order as failed that Webull has. Nobody cancels it, and it can fill.

**How to check:** This cannot be brought about on purpose with a few orders. If the log ever shows one of these refusals for an order, look into the app at once whether the order is there.

### W-16 Linked buying power

**Confirmed by a read-only check.** With linked buying power visible in the app, the crypto balance API consistently
reported zero for both `cash_balance` and `buying_power` and omitted `frozen_amount`. The money stays in the investment
account. The connector never requests that account's balance.

**Still open.** Will Webull accept a spot crypto buy through the API using linked money? With a positive spending
limit, two explicit zeroes and a complete order history, the connector uses the remaining limit as its USD balance.
That allowance cannot prove that funds are available. A missing or unreadable figure never qualifies.

**If Webull refuses.** A definite refusal under W-6, including a later confirmed `FAILED` without fills, pauses
linked buys for ten minutes and prompts the owner to check the app. The connector saves whether a buy used linked
money so a refusal confirmed after a restart also starts the pause. Sells, cancels and lookups continue.

**An unknown answer** includes HTTP 417 with `OPENAPI_DAY_BUYING_POWER_INSUFFICIENT` at placement. That code alone
does not prove whether Webull placed the order. The connector logs the uncertainty without issuing the linked-money
warning or pausing buys. The order stays `OPEN` with exchange id `UNKNOWN` and its money reserved. The connector
looks it up and never resubmits it. Other buys can use the remaining allowance. The hold can last longer than ten
minutes, for example if the lookup has found no other order since startup (W-8).

**How to check.** When live checks are authorized, confirm linked buying power in the app and use the single limit
buy in W-6 with a spending limit that covers its fee. Verify that the order is working in the app and by the W-7
lookup, then cancel it and verify the cancellation. An initial acknowledgement alone cannot establish acceptance.

### W-17 Order history for the spending limit

The connector assumes that `/trading/orders/historical-orders/list` accepts `account_id` and inclusive calendar dates in
`start_date` and `end_date` and covers the whole requested period. It asks from 61 days before the start date through
today in UTC. If dates refer to placement, that allows the 60 days of W-6 plus one day for the US calendar date.
The 60 days are typical. A longer-lived order could be missed. Check the maximum lifetime and compare an order placed
before the start but filled afterwards with the app. Check that Webull accepts the extra days without shortening the range.

The connector uses the exact `filled_time_at` to count fills. It expects groups in `data` with rows in `orders`, the running amounts,
average price and fees of W-10, a stable `order_id` even for a manual trade, and a `pagination_key` until the final page.
The stand-in models both possible date filters. **Webull's page size is unknown.** Check the number of orders and groups
on full pages, whether it varies, and whether the last page has no key. Compare the complete count with the app.
The connector reads at most 100 pages in four minutes and allows 30 seconds per page, including the wait for the request
budget. A smaller page size could block buys sooner. Even unfilled orders and orders from the extra 61 days count
towards the page limit, including when the start is today. See section 12 of the owner notes if the list grows too long.

The list must cover purchases and sales of every coin, including manual trades, partial fills, cancelled remainders and
orders from a previous bot. Check whether `filled_time_at` is the last execution and `place_time_at` is the original
placement, including on cancelled orders. Compare both times with the app when a purchase falls between two parts of
a sale. A wrong time can put proceeds on the wrong side of a purchase. Choose a start when no order was partly filled.
An order spanning that time could otherwise count earlier fills too.

One order lookup can combine several executions at the time of the last one. The connector counts proceeds at the
earlier of placement and fill, including for saved fills and the part seen only in history. With neither placement
nor a previous lookup, proceeds restore nothing. Sales come first at a tie. The running bot can also credit an
increase to purchases it had already seen before a successful lookup showed the smaller amount. It uses Webull's
purchase times for this, without comparing the bot's clock with Webull's. These observations are lost on a restart,
so the remaining limit can be lower afterwards.

This assumes order detail shows all executions up to the request and the times are comparable across pairs. A
stale detail answer could make earlier proceeds look new and restore too much. Check the running quantity against
the app before and after a partial sale, including when a purchase in another pair falls between executions.
Compare the result when both parts first appear together after a pause and when a lookup separates them.

If `filled_quantity` is absent, the connector assumes a priced `FILLED` row gives the full amount in `total_quantity`.
An incorrect total could misstate spending. Check this against the app for both bot and manual orders. Check whether
unfilled cancellations explicitly show zero. A missing quantity on a cancellation could hide a partial fill, so it
blocks buys, as does an explicit null quantity on any order.

For the same filled quantity the connector uses a fee reported in history, then the booked fees if history gives no fee.
It keeps a previously reported history fee through a later omission. For a larger quantity with no fee it estimates the
fee on the additional value only. Check whether fees in the list agree with W-10 and whether an initially missing fee
appears on later reads.

An unreadable page or row blocks buys. A silent date restriction, a missing order with no indication of a further page,
or a lag just after a restart can make spending look too low. A new bot cannot see fills known only to the previous one.
An unreported fee above the estimate has the same risk.

After approval, compare the list with the app for the W-10 purchase and an existing manual trade. Check both sides of
the start time, older dates, all pages and the delay until the last fill and fee appear. Compare the remaining limit
after a fresh start with no saved orders. Verify the history retention period and whether dates apply to placement or
execution before relying on it across restarts.
