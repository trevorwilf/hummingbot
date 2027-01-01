# Robinhood: what only a real account can prove

The connector `robinhood` was built from the official documentation of the Crypto Trading API, version 2, as it was read on
2026-12-26 from https://docs.robinhood.com/crypto/trading/. On 2026-12-31 a key was accepted
and the account was read. No order has been sent yet. This file lists what was assumed, what happens if an assumption is wrong,
and how to check it with a key.

The exchange works only in the stack without a VPN, and only while it is on the owner's list of allowed exchanges. Only the
owner puts it there, with `us_gate.py allow robinhood`.

Rules for the checks:

- The owner does each check, and only when live tests are allowed.
- No check risks more than 5 USD. Orders in the checks are limit buys far below the market, cancelled afterwards, unless the
  row says otherwise.
- The keys, the number of the account and answers with data of the account are shown to no AI tool and are written into no file
  of this repository.
- One account has one bot. Each program counts its requests alone, so two of them can pass the limit together.

## The checks

| No. | Assumption | If wrong | How to check with a key |
|---|---|---|---|
| R-0 | The customer agreement and Robinhood's announcement allow a customer's own program. The page of separate API terms that the API definition links to answered 404 on 2026-12-26. | The exchange stays off. No money is at risk before a key exists. | Try the address again before the first live test. The enrollment screen of the key shows the terms that apply. |
| R-1 | Robinhood accepts the signature. The printed example proves only the handling of the key and the order of the parts, with its body in the notation of a Python dictionary. The connector signs the path with its query and the JSON text that it sends, as the official sample program does. It uses the clock of its computer, and a timestamp is good for 30 seconds. | Every request gets 401 or 403. The connector does not become ready, the log says why, and no order is accepted. | Read `/api/v2/crypto/trading/accounts/`. This request has neither a query nor a body: R-4 proves the signature with a query, R-5 the one with a body. |
| R-2 | Exactly one account comes back, `is_api_tradable` is true, and `buying_power` is in USD. | The connector does not become ready, and the log says why. | The same answer. |
| R-3 | `trading_pairs` has the nine coins against USD with `asset_increment`, `quote_increment`, `max_order_size`, `min_order_amount` and `is_api_tradable`. The smallest order is below 5 USD. | A pair that is missing, cannot be traded or has unusable numbers gets no trading rule, and with that no price and no order. A smallest order above 5 USD cannot be tested live. | Read `/api/v2/crypto/trading/trading_pairs/`, all pages. |
| R-4 | One `best_bid_ask` request serves all pairs, with the key `symbol` repeated. | A pair that the answer lacks gets no new price, and after a refusal no pair gets one. The last good price of a pair stays in use until it is more than 15 seconds old, and until then new orders are still sent by it. So a failed request for the prices does not stop the trading at once. After these 15 seconds the pair has no price, and no order is sent. The connector does not ask for each pair alone instead. | Read `/api/v2/crypto/marketdata/best_bid_ask/` for nine symbols. |
| R-5 | Amounts and prices are accepted as decimal texts. The definition calls them numbers, the sample programs send texts. | Robinhood refuses the order with 400, and nothing is placed. The connector has to be changed to numbers then. | Place one limit buy of the smallest size. |
| R-6 | The rows of the order list carry `client_order_id`. The window of `created_at_start` and `created_at_end`, 300 seconds before and after the start of the order, finds it. The pages go on with `cursor`, and the last one says `next: null`. | An order of unknown outcome is never found. It stays open in the bot, with the id UNKNOWN and with the money that it holds, and the log names it every 5 minutes. The bot cannot cancel it, because a cancel needs the id from Robinhood. It is never ended wrongly, because nothing ends by absence here. See R-11. | Read the list for the order of R-5, and note how soon it appears. |
| R-7 | The key can read orders and `updated_at_start` returns all orders whose state or fill has changed, in whatever state they are. | Each start needs a successful list read even with no saved orders. A change omitted from a complete list may take more than three minutes to find with 20 open orders. If pagination runs out of time, the bot checks each order through R-6 and advances the start time only after usable reports for all of them. | Check the first list at startup and read the list with `updated_at_start` before and after the cancel of R-8. |
| R-8 | A cancel by the id from Robinhood answers with HTTP 200 and the order. The word for its state becomes `canceled`, also if Robinhood ends an order by itself. | No answer to a cancel ends an order, only a list does that, and what has filled is booked first. Only `canceled` confirms the cancel. But an order can also fill while its cancel is under way: with `filled` it ends as filled. With `failed` it ends as failed, or as cancelled if a part of it has filled. With a word that the connector does not know it stays open in the bot, and the log has an error. | Cancel the order of R-5 and read it. |
| R-9 | A fill shows in `filled_asset_quantity`, in `executions` and in `fee_charged`. The fee is the standard or the reduced rate. | The price or the fee of a fill is off in the records, and so is the break-even of the ladder. If `fee_charged` is missing, 0.95 percent is booked and marked as an estimate. | One limit buy at the market for the smallest size, a real purchase under 5 USD. Then compare the records with the app. |
| R-10 | `buying_power` falls by price times amount times one plus the standard rate when a buy is placed. | The reported USD total is off by the difference, because it is the buying power plus what the open buy orders can still cost. What compares its own book with that total, as the ladder does, sees a difference that is not there. If the buying power does not fall at all, the bot takes the money of its open orders for free, and only Robinhood refuses the order that is too much. | Compare `buying_power` before and after the order of R-5. |
| R-11 | Robinhood has no question for one order by its client order id, only lists. So nothing proves that an order never arrived. | This is what the connector is built for: no order ends because Robinhood does not show it, and no list is read to decide that, whatever R-6 and R-7 show. An order that never arrived ends only by the owner's step below. | Nothing to send. Look whether a newer documentation has such a question. |
| R-12 | Robinhood answers 429 when the limit is passed. Documented are 100 requests per minute for one account and 300 in bursts, and that the real values change and can differ for each address. The connector uses 90 at most. | With a lower limit there are more orders of unknown outcome: a 429 on placing proves nothing, so the order is kept and looked up. A cancel with a 429 does not count. Only a 429 to a question about orders starts a wait: the bot asks nothing more about orders for at least 5 seconds, or for as long as `Retry-After` says, up to 5 minutes. That counts only if it is a whole number of seconds, and not a date. A 429 to a placing or to a cancel starts no such wait, and cancels are sent also while the bot waits. | Not provoked. Read it from the log if it occurs. Requests that follow a 429 are no error by themselves, see on the left. |
| R-13 | A sell under backup withholding answers 422. | The order is refused and nothing is sold, until the owner has settled the tax status with Robinhood. What Robinhood withholds from a sell is in no record of the bot. | Only if it occurs. |
| R-14 | A refusal of an order has the status 400, 401, 403, 404 or 422 and the documented body: a `type` that fits the status, and in `errors` at least one entry, each with both a `detail` and an `attr`. `validation_error` fits only 400, `client_error` fits all five. Each `detail` is a text that is not blank. With `validation_error` each `attr` is a text that is not blank, with `client_error` it is null. Such an answer means that there is no order. The exception is an entry whose `attr` is exactly `client_order_id`: that order is looked up. | A refusal in another form does not end the order. It is kept as one of unknown outcome, and only the owner's step ends it. The other way round is worse: if an order exists in spite of such an answer, the bot calls it failed and does not look after it. | Send one limit buy far below the market that is worth less than `min_order_amount`. The connector refuses such an order itself, so this request is made outside of the bot, with the same signature, and only once. Before that, note its new `client_order_id`, its pair, amount, price and time. Compare the answer with every point on the left. Note the status, the `type`, each `attr`, and whether each `detail` is a text that is not blank, but not what it says. Then read the list of orders around that time: no row may have the `client_order_id`. Any other result is an unknown outcome: a good status, another form, an `attr` that is `client_order_id`, or no answer. Then send no further order, neither this one again nor one of another check. Look for the order in the list and in the app by what was noted. If it is there, cancel it, and wait until it is shown as ended. If it is not there, that proves nothing, see R-11: go on as in step 2 below. |
| R-15 | `filled_asset_quantity` and the sum of the quantities in `executions` are the same. The connector takes the larger one. | The price of one fill can be slightly off, if a report has an old amount and a new average. The next report with a larger filled amount puts the sum right. After the last fill there is none: if the average was older than the amount then, the difference stays. | During R-9 note both numbers from each answer, and whether they ever differ. |
| R-16 | The list with `state=open` also gives an order that is partly filled. The documentation names no filter for `partially_filled`. The bot reads its open orders with the filters `open` and `pending`, not from the whole history. | An order of another origin that is partly filled can be missing in the list of the open orders of a pair. The bot's own orders are not missing there: they are added from what the bot follows. | Only if it occurs: while an order is partly filled, read the list with `state=open`. |
| R-17 | The prices of `best_bid_ask` are those of now. The answer has no time. The connector counts their age from its own request. | A price that Robinhood itself repeats for a long time looks fresh, and orders are placed by it. | Read the prices of a busy pair several times in a minute, and compare them with the app. |

## A refused key

- HTTP 401 or 403 to a cancel stops new orders until Robinhood accepts a cancel or the bot is started again. One error line says so.
  The open orders stay as they are. They are looked up as before, and the bot goes on asking for their cancel.
- HTTP 401 or 403 to an order, or to a question for the balances or the orders, stops new orders until the balances can be read
  again.
- Before the first order the connector reads the list of orders once. If the key has no right to read them, the connector does not
  get ready, and no order is sent.
- **A long history and an order in doubt.** If the bot starts again with an order that Robinhood has never shown, and the list of
  changed orders since then is longer than the rate limit lets it read, the connector does not get ready. It places no order then.
  Follow the owner's step below.

## The owner's step for orders that Robinhood never shows

The log names such an order every 5 minutes with "The exchange does not show order". It keeps its money in the bot and its place
in the ladder, also after a restart.

The bot itself does not let go of the order. Only a new configuration does, because the saved orders belong to the
configuration. But that one knows neither the order nor the money that it holds. If the order is still alive then, it can fill
without any record, and the bot can place a second one in its place. So the new configuration comes last, and only when it is
certain what has become of each order that is in doubt. Until the owner begins with this step, the bot can go on under the old
configuration, which still knows these orders. From point 1 to point 4 it stays stopped.

There can be more than one such order. Look them all up first. Start the bot once, at the end. Section 1 of the
[notes for the owner](us_connectors_owner_notes.md) gives the same procedure in six steps. It shows how to find the orders
in the log and what to do if several fit.

1. Stop the bot in the usual way so it tries to cancel its open orders. Do not use a stop that leaves them open. The log names each
   order whose cancel failed or was not confirmed. All of these are in doubt, and those that Robinhood never shows are always
   among them. Do not start the bot again now.
2. Look among the open and past orders in the app for each order in doubt. Match the client order id from the log wherever
   it is shown. Check the pair, side, amount and price if you have them. The time in the log can be hours later than the order.
   While you wait for one, check the others.
   - If the app shows only Robinhood's id or several orders fit, look for the client order id under `client_order_id`
     on all pages of the order list in R-6. You can do this even with just the client order id and the pair. Use Robinhood's
     id from the same row to find the order in the app. If you cannot make the check or still cannot tell which order it is,
     give Robinhood support the client order id and the pair.
   - If it is open, cancel it in the app. Wait until the app shows it as cancelled or filled. Asking for a cancel is no proof.
   - If it is missing, that proves nothing (R-11). Look again on the next day, both in the app and in the order list of R-6.
     Look for the same client order id. If it is still in neither, give Robinhood support that id and the pair. Ask them to
     confirm that the order never existed. If it turns up, check how it ended or cancel it as above.

   As long as it is not certain of each of them that it has ended or never existed, stop here, and do not start a new
   configuration.
3. Compare each fill in the app with the bot's trades. Include partial fills, even on cancelled orders. What is missing in the
   trades is booked by no later start. Note its amount, its price and its fee from the app, outside of this repository. The
   balance has these fills, but the trades of the bot do not, so the settings of the new configuration have to take them into
   account. If one of the orders that the log called not shown was there, R-6 is wrong.
4. Only now start the bot once with a new configuration as in section 1 of the notes. Do not resume or start the old
   configuration again. Both bring the saved orders back.

## What is known and stays so

- What the text of an error says is never read, only its status, its `type`, its `attr`, and whether there is a text.
- Robinhood gives no price without a key, and the keys go to the trading connector only, so a strategy that needs prices of
  Robinhood without trading there gets none.
- What has ended has ended. If Robinhood reports a fill after it has called the order ended, the fill is not booked. One error
  line names the order and both amounts. Compare the records with the app then.
- The reported USD total is an estimate while buy orders are open. It can be too high while a cancel is under way. After a start
  it is too low until Robinhood has reported each buy order from before. The bot trades with the available amount, and that has no
  part of this estimate.
- The estimate of a fee is 0.95 percent, also for an order that rests. The rate that the account shows is not read, and a
  percentage in `conf_fee_overrides.yml` does not change this estimate. With a fixed fee, a token for the fee or a deduction from
  the returns in that file the connector does not start.
