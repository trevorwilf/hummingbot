# Crypto.com: what nobody has proven yet

The connector `crypto_com` is built from the documentation of the Crypto.com Exchange. All automated tests run against a
stand-in on the same computer, which answers as the documentation says, and where that says nothing, as we have assumed.

**Seen on a real account on 2026-12-31, with two small limit buys.** The first was accepted, found by its `client_oid`,
cancelled, and then shown as cancelled. The second was filled at once. Its fee was the 0.50 % for a taker of C-3, taken in the
coin that was bought. Everything else below is still open: selling, partial fills, the maker fee, refusals and lost answers.

Open before anything else:

- Whether every US account can create API keys.
- Which host serves a US account. The documentation knows only `api.crypto.com`.
- Whether reading market data through the API touches clause 7.5 of the terms.
- The fee table is not confirmed for a US account.
- The test environment is by invitation and for institutions only. So nothing can be tried without a real account.

## The checks

Each check with a key is done by the owner, and only when live tests are allowed. The public ones wait for that too. No check
risks more than 5 USD. The orders are limit buys far below the market that are cancelled afterwards, unless the row says
something else. No key, account number or balance belongs in this file or in a report about a check.

| No. | Assumption | If it is wrong | How to check it |
|---|---|---|---|
| C-1 | A US account is served by `api.crypto.com`, and the signature is accepted. | Nothing works. If the exchange refuses the key or the signature, no order is sent, see "A refused key" below. The connector has to be redone for the right address. | Call `private/user-balance` with a read-only key. |
| C-2 | Spot instruments have the `inst_type` CCY_PAIR. This is from the public source of ccxt and not from the documentation. The nine coins exist against USD. There is no smallest order value above 5 USD: the connector knows none. It takes `qty_tick_size` as the smallest amount and as the step of the amounts, but nothing finer than 0.00000001. | With another type there is no trading rule for any coin, so nothing is traded. If a `qty_tick_size` is finer than 0.00000001, the bot takes 0.00000001 instead, as long as that is a whole multiple of it. If it is not, that coin has no trading rule and is not traded. For an order that is too small the documentation has code 415, and that under HTTP 500. So it does not count as a refusal: the order stays open with its hold until the look-ups end it, see C-6. | Call `public/get-instruments`. It needs no key. |
| C-3 | The account pays the fees of the public table: 0.25 % as maker and 0.50 % as taker. The connector does not ask for them. | The distance at which a trade covers its fees is wrong, and so are the hold of a buy order and each estimated fee. The owner can set `crypto_com_maker_percent_fee` and `crypto_com_taker_percent_fee` in the fee overrides. An estimated fee stays at 0.50 %. | Call `private/get-fee-rate` and `private/get-instrument-fee-rate`. |
| C-4 | A post-only limit order with `client_oid`, `exec_inst` POST_ONLY and `spot_margin` SPOT is accepted. It is also the only request with a list in what is signed. | With HTTP 400 and one of the codes 208, 209, 213, 218, 220, 221, 308, 314, 315 and 318 the order has failed at once, and nothing is placed. After any other error the outcome counts as unknown: the order stays open with its hold and is looked up. It is never sent a second time. | Place one post-only limit buy far below the market. |
| C-5 | `private/get-order-detail` finds an order by its `client_oid` at once, and the words for its state are the documented ones. | Until it is found, the order is open with its hold, and a warning names it. If the answer to the placing was lost as well, and the look-up lags by more than 10 minutes, the order can be ended as failed although it exists. A word that is not known changes nothing: the order stays as it is, and the look-up counts as failed. | Read the order of C-4 and note the delay. |
| C-6 | For a `client_oid` that the exchange does not know, `private/get-order-detail` answers with HTTP 200 and code 40401. | With another code or status a missing order never ends by itself. Each look-up counts as failed, the order keeps its hold, and the range inventory ladder places nothing new meanwhile. No other strategy looks at that. After a restart no new order is sent, as this one was never looked up. The owner has to see in the app whether the order exists. Only a start under a new configuration leaves it behind. | Read a `client_oid` that was never sent. |
| C-7 | A cancel by `client_oid` works, and the state is CANCELED then. What a cancel is answered for an order that has already ended is not documented. | The answer to a cancel never counts as the end. The order stays open until a look-up shows its end, and the cancel can be sent again. | Cancel the order of C-4 and read it. Then cancel it once more and note status and code. |
| C-8 | `cumulative_quantity`, `cumulative_value` and `cumulative_fee` grow with the fills, for spot too, and `fee_instrument_name` is the token of the fee. The sign of a fee that the account pays is not documented. | The fee is booked with the sign that it has. If a minus means a fee that is paid, the records show it as income, and the result is too good by twice the fee. Without the fee or its token an estimate of 0.50 % in USD is booked. Without `cumulative_value` a fill is not booked until a later look-up has it. | One limit buy at the market for less than 5 USD. This is a real purchase. Compare the app with the trade in the bot and with the log line "the exchange reports a fee of". |
| C-9 | A post-only order that would take liquidity is accepted first and then ended as REJECTED, which the look-up shows. | The order counts as open until a look-up shows what became of it. If the exchange refuses it with a code of its own, for example 43005, the outcome counts as unknown, and it ends as in C-6. It is never placed twice. | One post-only buy above the best ask, for the smallest amount that the bot takes, see C-2. If the exchange ignores POST_ONLY, this buys. |
| C-10 | A `client_oid` that is sent again is answered with one of the codes 204, 205 or 40006. | Nothing. The connector sends no order twice, and each code that is not listed in C-4 counts as unknown anyway. | Not provoked. |
| C-11 | Too many requests are answered with HTTP 429 or with code 42901. | The connector does not notice that it has to wait, and goes on asking about its orders at the usual interval. No order is lost: an unknown code proves nothing. | Not provoked. |
| C-12 | In paper trading a resting buy fills when the best ask reaches or falls below its price. A resting sell fills when the best bid reaches or rises above its price. With enough paper money or coins, the whole order fills at its own price, whatever amount the book shows. The bot asks for 20 levels every 2 seconds and sees no public trades. | A real order might fill only in part. The bot can also miss a price between two checks. | Compare a paper fill with the best price and the amount on offer in the public book. |
| C-13 | A maker rebate is a fee below zero. It is booked as it is. | See C-8: with the other sign a rebate is booked as a cost. | Only if the fees of the account in C-3 have a rebate. Then compare a maker fill in the app with the log line of C-8. |
| C-14 | `reserved_qty` in `position_balances` includes orders once they reach NEW or ACTIVE. PENDING still awaits the matching engine, so the connector keeps its hold until a balance requested after NEW, ACTIVE or an end. | An earlier reserve can temporarily count twice. A later reserve can make the available amount too high. Insufficient funds code 306 under HTTP 500 leaves the outcome unknown. | Compare `quantity` less `reserved_qty` before and after the order of C-4 with the states seen in C-5. |
| C-15 | `next_cursor` in the list of the instruments is a text, and missing or empty on the last page. | With any other form that list is not used at all, and the bot goes on asking for a new one. As long as there was no good list since the start, there are no trading rules, and nothing is traded. After a good one trading does not stop: its rules and symbols stay, and orders are sent by them while the prices are fresh. A new step, or a coin that is no longer tradable, is not noticed then. The log says "Could not fetch new trading rules". | See the answer of C-2. |
| C-16 | When the exchange calls an order ended, `cumulative_quantity` has all its fills. | The fills that are missing are in no trade. See below. | After each check compare the trades in the bot with the app. |
| C-17 | Each answer to a signed request carries the `id` and the `method` of its request, as the common reference documents, also an error. The `id` can come as a number or as a text. | An answer that lacks one of the two, or has another one, proves nothing: no order fails, ends or counts as cancelled by it. If the exchange leaves them out always, the balances cannot be read, the connector does not get ready, and no order is sent. If only errors lack them, a refused order stays open with its hold until the look-ups end it, and if the answers of C-6 lack them, a missing order never ends by itself. HTTP 401 and 403 count without them. | Look at the raw answers of C-1, C-4 and C-6: are `id` and `method` there, and are they the ones of the request? Note only yes or no. |

## What was decided

- **A missing order.** It ends as failed after three clear answers in a row with the not-found code of C-6 to the question for
  exactly this order. The first one counts if it was asked for at least 5 minutes after the sending, or after the start if the
  bot was restarted. The next one counts if it was asked for at least 2.5 minutes after the one before. The last one comes at
  least 5 minutes after the first. Two more things are needed: Crypto.com has never shown the order, and since the start the
  same question has found another order. The lists and the history are not read for this. The owner can still decide that no
  order ends because it is missing.
- **What counts as shown.** The order has an exchange order id or a booked fill. These are saved and still count after a restart.
  Or an answer to a question about this order or to its placing has named it, also one that could not be used. An answer to its
  cancel is such a sign only if it names an exchange order id that can be used: a whole number from 1 to 9223372036854775807. An
  answer to a cancel with the client order id alone is none. What an answer has shown counts only until the bot stops, as it is
  saved nowhere. So after a restart an order can end as failed although Crypto.com has shown it before. If an order from before a
  restart ends as missing, look in the app for what became of it.
- **No order without fees.** Without `DEFAULT_FEES` in the connector no order is sent, because a fill whose fee the exchange does
  not name could not be booked.
- **A refused key.** HTTP 401 or 403 on a cancel blocks new orders until the exchange accepts a cancel or the bot is started again.
  On placing or a signed read, HTTP 401 or 403 blocks new orders until a successful balance read. Codes 40101 to 40104 on a
  signed read with the matching `id` and `method` (C-17) also require a successful balance read. Public requests for instruments,
  books and last prices use no key and cannot trigger these blocks.
- **A fill after the end.** What Crypto.com reports as filled after it has called the order ended is not booked. One error line
  names the order and both amounts. The connector does not ask for an order again that has ended, so only an answer that was
  still on its way can show this.
- **A fee below zero.** It is booked as it is, see C-8 and C-13.
