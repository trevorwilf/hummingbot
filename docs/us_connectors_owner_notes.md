# Robinhood, Webull and Crypto.com: notes for the owner

**Only Crypto.com has had real orders so far.** On 2026-12-31 one small limit buy was placed and cancelled there, and one was
filled. Selling there is still unproven. At Webull and Robinhood the bot has only read the account: placing and cancelling
orders, fills and fees remain unverified. What the check of Webull showed about linked buying power is in section 12.
The other guidance comes from the bot and the exchanges' documentation.

For each situation there are three things: how it shows, what it means, and what to do. A `…` in a line of the log stands for
an order id or for another text that is different each time. The pairs and numbers in these lines are examples. Crypto.com always
means the Exchange of Crypto.com here, and "the app" is the place where you see your orders on that exchange.

| Situation | Section |
|---|---|
| The exchange does not show an order | 1 |
| The bot says that a saved order is damaged | 2 |
| A fill comes after the end of an order | 3 |
| Switching an exchange on or off | 4 |
| Keys, and a key that is refused | 5 |
| More than one bot, and the portfolio in the API | 6 |
| No price, no connection, and questions about depth | 7 |
| Paper trading | 8 |
| Fees, and what to set in the ladder | 9 |
| Two entries in `conf_client.yml` | 10 |
| Webull when the crypto account shares buying power | 12 |

## 1. The exchange does not show an order

**How it shows.** The log has this line, and again every five minutes:

`The exchange does not show order … (UNKNOWN) of BTC-USD. That does not prove that it has ended. So it stays OPEN, and what it holds stays held.`

Mostly there is this line before it: `Nobody can say whether the exchange has order … (…). It is kept, and not sent again.`

If the first line says `PENDING_CREATE` in place of `OPEN`, the bot ended before it had an answer, and was started again.

**What it means.** The bot has sent an order and got no clear answer. The order can be on the exchange, or it never arrived.
The bot does not send it a second time. The order stays open in the bot, and its money stays reserved. The bot asks for it again
and again, until the exchange says what became of it. A ladder leaves the place of this order empty until then.

**What to do on Robinhood.** Robinhood has no answer that says "there is no such order". The bot keeps asking under the old
configuration. If the line keeps coming, follow these six steps. **Keep the bot stopped until you know for certain that each
order in doubt has ended or never existed.** That the app does not show an order proves nothing. A new configuration knows
nothing of these orders. An old order can still fill, and the bot can place a second one.

1. Stop the bot in the usual way so it tries to cancel its open orders. Do not use a stop that leaves them open.
2. Keep a list of all orders in doubt. Add each order whose cancel failed or was never confirmed. The stop names the exchange
   and the order id in a line like `Order … on robinhood may still be open.` The stop record has the same two things.
   This is the client order id that the bot gave the order. The app can show another id for the same order.
3. Look for this order id in the log. The line from its placing has the rest:
   `Created LIMIT BUY order … for 0.001 BTC-USD at 60000.` That is the side, the amount, the pair and the price. The order was
   sent before the time at the beginning of the line, never after it. This is the time of the bot's own clock. The app has the
   clock of the exchange, so the same order can stand a few seconds later there. Mostly it was sent at most about 15 seconds before. But if
   the bot was started again after it had sent the order, the line can come only when the exchange shows the order to the bot for
   the first time. That can be hours after the sending, and the line looks the same.
4. Look among the open and past orders in the app. Include older orders too. Match the client order id from step 2 wherever
   it is shown. Check the pair, side, price and amount against what you found in the log. If the app shows only the exchange's
   id or several orders fit, see "How to check by the client order id" below.
   - If it is open, cancel it in the app. Wait until the app shows it as cancelled or filled. Asking for a cancel is no proof.
   - If it is missing, look again on the next day. Check both the app and the order list at Robinhood. At Webull and
     Crypto.com, check the app and ask for this one order. Use the client order id as shown below. If the order is still
     missing, give the exchange's support that id and the pair. Ask them to confirm that the order never existed.
     If it turns up, check how it ended or cancel it as above.
5. Do steps 3 and 4 for every order in doubt, including each one named at the stop. While you wait for one, check the others.
   Compare each fill in the app with the bot's trades. Include partial fills, even on cancelled orders. Note the amount, price
   and fee of any missing fill in your own records. The balance includes it. No later start adds it to the bot's trades.
   Allow for it in the new settings.
6. If even one order is still in doubt, leave the bot stopped. Once you know each one has ended or never existed, start
   the bot once with a new configuration. Do not resume or start the old configuration again. Both bring the saved orders back.

**How to check by the client order id.** The line from step 3 can be in the log of an earlier bot. Even if you have only
the client order id and the pair, you can still look for that exact order.

- At Robinhood, look for the id under `client_order_id` on all pages of the order list in [R-6](robinhood_unproven.md).
- At Webull, ask for one order by `client_order_id` as in [W-7](webull_unproven.md).
- At Crypto.com, ask for one order by `client_oid` as in [C-5](crypto_com_unproven.md).

If the answer also gives the exchange's id, use it to find the order in the app. If you cannot make the check or still
cannot tell which order it is, give support the client order id and the pair. Do not guess. A ladder can place several
orders of one pair at the same moment. The warning in the log can come hours later.

At Webull another bot with its own app key can use the same account. Stop that bot first. Once all bots are stopped, cancel
each open order of theirs in the app. Wait for the app to show how each ended. If you cannot tell whether an order is yours,
keep the bots stopped until you know. Even if nothing is open in the app, follow steps 4 and 5 for every order still in doubt.

**The new configuration.** Three things in it count:

- Its own name has to be new, one that no configuration had before. The saved orders belong to the old name.
- The id of the ladder has to be new, one that no ladder had before. With the old id the ladder would go on with the profit and
  loss of the old one.
- `state_file_name` of the ladder has to be empty. If there is anything in it, take it out. The ladder then names its files after
  its new id. A name of your own can lead to the old books although it looks new: with `ladder` and with `ladder.json` the
  ladder uses the same file for its money, `ladder.purse.json`. If a ladder with a new id finds the books of the old one, it does
  not take them over, and places no new order.

The ladder then starts new books. Keep the files of the old one. You need them if you want to compare something later.

**What to do on Webull and Crypto.com.** These two can answer "there is no such order". Wait first, and leave the bot running.

An order that the exchange has never shown ends by itself as failed, at the earliest about ten minutes after it was sent or after the last start of the bot, once the exchange has said clearly three times in a row that it does not have the order, where the bot asks more often than that and not every such answer counts:

- the first one counts only if the bot asked at least five minutes after the order was sent, or after the last start of the bot
  if that was later;
- each further one counts only if the bot asked at least two and a half minutes after the last answer that counted, so the third
  comes at least five minutes after the first;
- none counts before the bot has found another order of its own there since its start, by the same kind of question;
- a question that fails in between starts the count over;
- none counts any more once the exchange has shown the order when the bot asked for exactly this one, where a list with the order
  in it is no such sign, and an answer that the bot could not use is none any more after the next start of the bot;

and then the log says `Order … of BTC-USD has failed. The exchange does not know the order. It has said so 3 times in a row, over 310 seconds, and has never shown the order.` Check the app. If the order is open after all, cancel it there. Wait until the app shows it as cancelled or filled. Note any fills as in step 5.

Wait at least a quarter of an hour, and count it anew from each start of the bot. That is no limit: it can take longer, and the
bot goes on asking for the order. If you decide to stop waiting, follow the six steps above. In step 4 use the check for
one order in W-7 or C-5. Keep the bot stopped while any order is in doubt.

**On all three:** once the bot has saved the id that the exchange has given an order, or has booked a fill of it, the order never
ends only because the exchange does not show it any more. The line from above then has this id in place of `UNKNOWN`. If it keeps
coming for such an order, follow the same six steps. Include this order even if the stop does not name it.

## 2. The bot says that a saved order is damaged

**How it shows.** At the start, and again with every order that is refused, the log has an error with this text:

`No new order is sent, for any pair, because of what is damaged in the saved state: order … of BTC-USD. It is kept as it was saved, is not looked after, and can be on the exchange. This ends only with a start under a configuration that does not bring it along.`

The status display of a running strategy does not show it. Only the log does.

**What it means.** The database of the bot is damaged at this order. The bot changes nothing about the order and does not ask
the exchange for it. It sends no new order on this exchange. It still looks after the other orders that it had.

**What to do.** Follow the six steps in section 1. The stop does not name the damaged order. Add its id and pair from the
error line to the orders you check. Keep the bot stopped until you know what became of every one of them.

**The id in this line can be wrong itself**, because it comes from the damaged entry. So "there is no order with this id" proves
nothing here, also if the support of the exchange says it. Go by "If you cannot tell which order it is" in section 1: with the bot
stopped, no order may be open in the app that you have not placed yourself.

## 3. A fill comes after the end of an order

**How it shows.** One error line in the log:

`Order … has ended with a filled amount of 0.5, but now the exchange says 0.7. The difference is in no trade and is not booked any more.`

**What it means.** The exchange first called the order ended, and named more filled amount later. The list of trades lacks the
difference. The balance is right, because it comes from the exchange.

**What to do.** Compare the order with the app of the exchange. The app is right. The line comes once for each order.

## 4. Switching an exchange on or off

All three are switched off until you allow them at the gate of the stack without a VPN. NonKYC and MEXC can never be allowed
there. The stack with the VPN never uses these three.

**How it shows.** This command on the NAS says for each exchange `ALLOWED since …` or `not allowed`:

`sudo python3 -I -B /mnt/sharedrive/.hummingbot-us/us_gate.py list`

**What it means.** The gate is the only way out of that stack. A bot cannot reach an exchange that is not allowed. It cannot
place, cancel or look up anything there.

Once you allow an exchange, it is a way out for any program in the stack that has your key. The gate checks the name
at the start of the connection. It cannot see what the program sends inside it. It cannot tell who placed an order.

**What to do to switch one on.** The same command with `allow robinhood`, `allow webull` or `allow crypto_com` in place of
`list`.

**What to do to switch one off.** The open orders have to go first. The gate ends the connections at once, and after that the bot
can cancel nothing any more. Orders that are still open then stay on the exchange and can fill.

1. Stop every bot that uses this exchange. A stop cancels its open orders.
2. Read what the stop says. No order may be left.
3. Look in the app whether an order is still open. If so, cancel it there.
4. Only then use the same command with `remove` and the name.

If you have switched it off too early, cancel the open orders in the app.

## 5. Keys, and a key that is refused

You enter the keys yourself, in the dashboard of the stack without a VPN. Never write them anywhere else: not into a chat, a
file, a configuration or a document. Nobody and no program needs them from you in another way.

Never give a key the right to withdraw or transfer money or coins. If the exchange lets you, set the key to work only
from your home's internet address.

It is best to use a separate browser profile for the dashboard and the purse panel. A profile keeps the sign-ins for
these two pages apart from your everyday browsing. Use it only for these two pages.

**How it shows that a key is refused.** The log says `Failed to update balances.` and, for each order that a strategy wants to
place, `The exchange refuses the key or the signature, so no new order is accepted.`

**What it means.** The exchange does not take the key, or not any more. The bot places nothing new until it can read the balances
again. This says nothing about your open orders. They stay as they are.

**What to do.** Look on the page of the exchange whether the key is still valid and may trade. If it is and the balances can be
read again, the bot goes on by itself. If you need a new key, enter it in the dashboard. A bot that is running keeps the old one,
so it has to be started anew. While the key is refused the bot cannot cancel either. Use the app if an order has to go.

**A key of another account** needs a new configuration, see "The new configuration" in section 1. The saved orders belong to the old
account, and the new one does not know them. For the same reason never start a configuration again that another one has gone on from:
it does not know what has been booked since.

## 6. One bot for each account or key

Use one bot for each account. That bot can trade several pairs.

At Webull a second bot with an app key of its own has a limit of its own for its requests. But both use the same money and the same
coins, and neither knows the orders of the other. So they can both want to sell the same coins. Let two bots use one Webull account
only if they trade different coins, and give each a part of the USD that you have set in its configuration.

**How it shows if there are two.** The log speaks of too many requests, and orders and balances are read late or not at all.

**What it means.** Each exchange allows only so many requests in a minute. Each bot counts only its own. Two bots together go over
the limit, and then a cancel can be refused too.

**What to do.** Stop one of the two bots. The API may stay on alongside one bot. It reads balances every five minutes.
It also asks for lists of coins and for prices. It has a counter of its own. The exchange counts the requests of the API
and the bot together against the same limit.

If the log still speaks of too many requests with one bot, check what else uses that account or app key. Check open orders
in the app. If you need to cancel one there, wait until the app shows it as cancelled or filled.

**The portfolio in the API.** While the bot has open buys at Robinhood, the portfolio shows too little USD in total. While
the bot has open sells at Webull, it shows too many coins as available. The API does not know the bot's orders. The bot
itself counts them correctly. Check the app before you use the money or the coins.

## 7. No price, no connection, and questions about depth

**A price older than 15 seconds counts as no price.**

- How it shows: `BTC-USD has no price: the exchange no longer lists a trading rule for it, or gave no good price in the last 15.0 seconds.`
- What it means: the bot places nothing new for this pair. This alone cancels nothing. Orders that are open stay on the exchange
  and can fill.
- If only the price is missing and the bot still has its connection to the exchange, the range ladder does more after 15 minutes.
  It asks the exchange to cancel all its open orders. The log says
  `market data has been unavailable for 900.0s. Entering hard-pause mode and winding down active ladder orders.` This is how the
  ladder is set without a change of yours: `max_market_data_unavailable_seconds` is 900, and
  `cancel_orders_on_market_data_hard_pause` is on. Such a cancel can fail. It has worked only when the log says
  `Successfully canceled order …`. Until then the order can still be open, and can fill. When the price is back and the old
  orders are gone, the ladder places new ones.
- **Orders from a previous run.** The price timeout applies to the current run's executors. After a clean stop the ladder
  waits for any remaining orders and books their new fills. After an interrupted run it also asks to cancel the orders
  it took over, even while prices are missing (section 11).
- What to do: mostly nothing. `BTC-USD has a price again.` says that it is over. If it does not come, look whether the exchange
  is allowed at the gate (section 4) and whether its app works. If you want to know which orders are still open, look in the app.

**The bot has no connection to the exchange at all.**

- How it shows: mostly by `Network status has changed to NetworkStatus.NOT_CONNECTED. Stopping networking...` The line about the
  missing price does not always come then. `Network status has changed to NetworkStatus.CONNECTED. Starting networking...` says
  that the connection is back.
- The ladder watches for missing prices even while the connector is unready. At the timeout it asks each active
  executor to stop. While prices are missing, the executor retries cancellation at most once a minute. Until the
  exchange confirms an end, the order can still fill.
- What to do: if an order has to go, cancel it in the app. A stop of the bot cannot cancel it either as long as there is no
  connection. Look whether the exchange is allowed at the gate (section 4) and whether its app works. When the connection is
  back, the bot asks for its orders by itself and books what has filled. The ladder can then place new orders. If you do not want
  that, stop the bot.

**Robinhood and Webull give the best prices only.**

- Each book shows one buy price and one sell price. Webull gives the amount on offer at each of these prices.
  Robinhood gives no amount. If you see a 1 there, it only fills the place.
- Neither exchange says how much is on offer beyond those two prices. The bot refuses questions about depth on both.
  A strategy can get the answer `The order books of … have the best bid and the best ask only, so they say nothing about volumes.`
- What to do: use no strategy there that needs depth. The range ladder needs none. It reads only the best buy price, the best
  sell price and the middle of the two. Crypto.com has depth, as a picture that is taken every two seconds.

## 8. Paper trading

Paper trading works with Crypto.com only.

**How it shows.** If you try it with one of the other two, the log says
`The exchange robinhood gives prices only to a signed request, so paper trading on it is not possible.`

**What it means.** Paper trading has no key, and Robinhood and Webull give no price without one.

**What to do.** Use Crypto.com for paper trading. It has to be allowed at the gate for that too.

**If the bot ends right after its start** and `logs/errors.log` has a line with `uses_gateway_generic_connector`, the bot does not know
`crypto_com_paper_trade` yet. An existing `conf_client.yml` keeps its old list of exchanges for paper trading. Section 10 says how
Crypto.com gets into it.

In paper trading a program that keeps holding an order book can read a price older than 15 seconds for a moment. No real order is
priced that way.

## 9. Fees, and what to set in the ladder

| Exchange | Fee for each side | `fee_rate` in the ladder | A buy and its sell must be further apart than |
|---|---|---|---|
| Robinhood | 0.95 % (standard) | 0.0095 | 1.918 % |
| Robinhood | 0.50 % (reduced) | 0.0095, until your fills show the lower fee | 1.005 % |
| Webull | 1 %, **an estimate** | 0.01, until your first real fill | 2.02 % |
| Crypto.com | 0.25 % for an order that rested, 0.50 % for one that was filled at once | 0.005 | 0.501 % if both rested, 0.752 % to 0.754 % if one of them did, 1.005 % if none did |

For Robinhood and Crypto.com these are the fees for less than 10,000 USD of trades in 30 days. At Robinhood the orders of a bot pay
the standard fee until Robinhood has introduced the reduced one everywhere. The fees of Crypto.com are not confirmed for an account
in the US.

**What the distance means.** At this distance you earn nothing, and below it you lose. An example for Robinhood: if you buy at 100,
the sell has to be above 101.92. Leave some room.

**The bot rounds your prices to the price step of the exchange**, a buy and a sell each for itself. With a cheap coin that can take
away more than your profit. An example with a step of 0.01: you write a buy at 0.60 and a sell at 0.615, which is 2.5 % apart. The
sell goes out at 0.61, and that is only 1.67 % apart: a loss at Robinhood. So write prices that fit the step, and look in the app
at what the first orders really say.

**How much the ladder reserves.** For a buy the ladder uses the higher of `fee_rate` and the connector's limit buy
reserve rate. The connector's floor still applies if you leave `fee_rate` at 0.002. On Crypto.com a sell can cost a fee
in the coin sold, so the ladder also reserves coin using the higher of `fee_rate` and the taker rate.

**How the ladder books a fee.** A fee in either asset reduces that asset. A named zero costs nothing. A fee in a
third token stays in the record and leaves both sides of the purse unchanged, even if the bot can convert it to USD.
When one of these three exchanges omits a fee, the connector supplies the estimate below. The ladder uses `fee_rate`
for booking only when it has no fee at all. Your price spacing is still up to you.

**The Webull fee is a guess.** Webull publishes no figure. After the first real fill look in the app what it has cost, and correct
`fee_rate` and your distances.

**When the exchange does not name the fee of a fill.**

- How it shows: `The exchange does not say the fee of fill …. It is booked with an estimate.`
- What it means: the trade has an estimated fee: 0.95 % at Robinhood, 1 % at Webull and 0.50 % at Crypto.com. At Crypto.com that
  is the fee of an order that was filled at once. The bot takes it for each fill without a named fee, also for one of an order
  that rested, which should cost only 0.25 % by the table above.
- What puts it right: only a later fill of the same order, if the exchange then names the total of the fees in the same currency,
  mostly USD. That later trade gets the difference. So it can show a fee that is too low, or even below zero. The sum counts.
- What does not put it right: a total that the exchange names without a new fill, and one in another currency. For the second there
  is a line: `Order … has fees in USD and BTC now. What is booked in one of them stays as it is, also an estimate, because nobody can set one token off against another.`
- What to do: nothing as long as the order is open. When it has ended, compare its fee with the app if its last fill had an
  estimate, or if the line about two currencies came. The app is right.

**When the fee of the last fill comes too late.** This can happen at Webull.

- How it shows: `Order … has ended as FILLED, and the exchange names 0.02 USD more of fee than was booked in that token with its fills. That amount is in no trade.`
  If the exchange names the fee even later than that, there is no line at all.
- What it means: this part of the fee is missing in the list of trades. The balance is right.
- What to do: compare the fee of the order with the app. The app is right.

## 10. Two entries in `conf_client.yml`

The rate source tells the bot what a coin is worth in USD. A new installation of the stack without a VPN gets the source
`us_local`. It asks nobody. The rates come from the order books of the bot itself.

**An existing `conf_client.yml` keeps its old rate source.** The installation never writes over this file.

**How it shows.** Values in USD can be missing, and the log of the gate can have lines with `REFUSED name …` for an exchange that
you have never allowed.

**What it means.** The old source asks one certain exchange. As long as that one is not allowed at the gate, it gets no answer.

The second entry is the list of exchanges for paper trading. In an old file Crypto.com is missing in it, see section 8.

**What to do.** Changing them is a step of its own after the installation. It needs your yes, and nobody does it without that. The
entries in the file are then:

```yaml
rate_oracle_source:
  name: us_local
paper_trade:
  paper_trade_exchanges:
  - kraken
  - coinbase_advanced_trade
  - crypto_com
```

Everything else in the file stays as it is.

The file is `api/data/bots/credentials/master_account/conf_client.yml` in the folder of the stack. A new bot starts with what is
in there. A bot that is running does not notice the change.

## 11. When the range ladder stops after a kill

The error line shows the run id and start time, the purse and wallet, recorded trades since the last
state write before review, and open or unknown orders. Status updates the amounts and open orders.
The trade list can be incomplete. Compare it with the exchange. The ladder keeps booking new fills
and retries cancellation once a minute while the connector still follows a restored order.
It places nothing and leaves the fund uncut until all orders are resolved and you answer.

- To keep the books, set `after_crash: go_on ID` with the exact run id shown.
- To count the fund again from the wallet, increase `reseed_generation`. The ladder waits for late
  fills and a fresh, complete balance before it uses the new generation.

Each answer applies once. Restarting leaves the review open, even if an older version ran in between
and kept the run marker. An unreadable marker gets a new review id and an unknown start time.

## 12. Webull when the crypto account shares buying power

With linked buying power, the money stays in the investment account. A read-only check confirmed that the app can show
buying power for crypto while the crypto API reports zero for both `cash_balance` and `buying_power`. The first balance
log compares only those two fields. A “no” there tells you nothing about linked money. The bot never reads the balance
of the investment account.

The two settings go in the Webull connector file `webull.yml`. Neither is secret. Leave the encrypted entries alone.
Older files still work. With `webull_spending_limit_usd` at zero, the bot skips the history check and uses no linked
money. **Zero still allows spending cash held in the crypto account.**

When setting up Webull with `hbot connect webull`, enter the start time first and the limit next. To keep the usual cash
rules, leave the time blank and enter `0`. If you use `--keys-stdin`, include both fields even when using those defaults.

For example, to allow up to 10 USD in all, put both lines in the file before starting the bot. Replace the example time
with yours. Use `Z` for UTC or include the offset from UTC. Choose a time when no order was partly filled. Webull can
show all the fills of one order together under one time.

```yaml
webull_spending_limit_since: "2026-12-01T00:00:00-07:00"
webull_spending_limit_usd: 10
```

A positive limit needs a date, time and time zone. It caps all USD the bot can use, even if the account has cash of its own.

- When `cash_balance` and `buying_power` are both exactly zero, the bot shows the unused limit as total and available USD before
  order holds. **This is your spending allowance. Only Webull can confirm whether it will accept an API buy with
  linked money.** Check the app before setting a limit, since an empty account can also report two zeroes.
- If either figure is positive, the bot takes the higher of buying power and cash left after Webull freezes money,
  capped by what remains of the limit. Open buys set money aside in either case.
- If either figure is missing or unreadable, the bot blocks buys until a complete balance arrives.

**If Webull definitely refuses a buy with linked money**, the bot warns once and makes the linked USD unavailable
for ten minutes. Check buying power and orders in the Webull app. The pause leaves sells, cancels and order lookups
alone. It lasts through a reconnect, but restarting the bot clears the timer. If Webull reports a saved linked buy
as `FAILED` without fills after a restart, that report starts a new pause.

**An unknown answer** keeps the order open and its money set aside. This includes HTTP 417 with
`OPENAPI_DAY_BUYING_POWER_INSUFFICIENT` when placing a buy. The log says `Nobody can say whether the exchange has order …`.
That answer alone triggers no linked-money warning or pause. The bot looks up the order and never sends it again.
It can still place other buys with the rest of the limit. Check the order in the app. Its hold can last longer
than ten minutes (section 1).

Every purchase in this crypto account since the configured start counts, including other coins and orders placed by hand. Fees
count too. A missing fee is estimated at 1 percent. The bot counts the fills it has recorded in time order, sales first
if times match.
Selling restores only what you have used so far. If you spend 6 USD including fees and get 5 USD back, a 10 USD limit
leaves 9 USD. Getting 7 USD back instead restores the full 10 USD. The extra dollar is gone from the calculation.
Your next 5 USD purchase including fees would leave 5 USD.

Webull can combine several parts of a sale in one update. The bot normally counts the proceeds only against
purchases made before you placed the sell order. For example, suppose you buy while a sell order is open. If the
bot then checks the sale and sees that part is still open, later fills of that part can restore the purchase too.
Without that check, even a sale reported after the purchase might have filled mostly before it. A restart loses
these checks, so the bot may show less money left. Without a placement time or a check, the sale restores nothing.

Keep the same start time and limit when restarting or replacing the bot. Moving the start forward leaves older spending
out. Run one bot at a time. Before switching, check the app for open orders and make sure recent fills appear in Webull's
history. A new bot with an empty folder relies on that history. A running bot also counts fills it has seen while the
list catches up.

**When you start the bot**, the strategy waits for the first complete history. If that read keeps failing,
the strategy cannot manage or cancel open orders, including orders from before the restart. They can still fill.
Check the Webull app and cancel any unwanted orders there. Other strategies in the same bot may also be waiting.

After that first read the bot checks again when orders end and otherwise about every five minutes. During a refresh
it uses the last complete list and its own fills. A manual trade can take five minutes or longer to show up. Avoid
trading by hand while the bot is buying.

**If a refresh fails or the network reconnects**, the last known USD total stays on display. It may be out of date.
Available USD is zero and the balance stays unsettled. Buys are blocked until the bot reads the full history again.
Once the connection and regular polls recover, the running strategy can check and cancel orders while that read is
still pending or failing. Look for the warning about Webull order history. The bot normally retries about 30 seconds
after a failure. Wait for a complete read before starting a new strategy, especially if you allow it to start with
unavailable funds.

**For a long history**, raise `other_commands_timeout` under `commands_timeout` in `conf_client.yml` before using
`hbot connect` without a name, `hbot balance` or the client's status check. These commands normally allow 30 seconds.
A single balance check can wait up to four minutes for history alone. Allow time for the other requests too, for
example 300 seconds in all. A timeout can interrupt the check of all exchanges even with working keys. Raising this
setting gives the commands more time. It does not change Webull's page or request limits.

**If the list exceeds 100 pages, retrying with the same start time will not shorten it.** Even cancelled orders take
space. The bot asks for 61 extra days before the start in case Webull lists orders by the day you placed them. This
allows for an order that stayed open for 60 days and a difference in calendar dates. Check with Webull that this covers
your orders. A complete read can take up to four minutes.

To shorten the period safely, stop the bot and make sure there are no open orders or missing fills. **Even a start
today still includes the last 61 days.** If those orders alone exceed 100 pages, keep the bot stopped and wait until
enough of them are older than 61 days before choosing a new start. Allow room for new orders too.

Use the complete account history to work out how much of the old limit remains, counting each purchase, sale and fee
as above. Pick a new start after those fills and before any further trade. Set the new limit to **only the amount
left** at that time. For example, if 4 USD of a 10 USD limit is still used up, enter 6 USD. This smaller limit also
caps later sale proceeds. If nothing remains, you cannot verify the amount, or the shorter list still cannot be read
in full, keep the bot stopped. Setting the limit to zero would let it spend the crypto account's own cash.
See [the checks for a real account](webull_unproven.md#w-16-linked-buying-power).
