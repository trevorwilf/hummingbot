# The ladder, simpler: design (2026-12-29)

What `controllers/market_making/range_inventory_ladder.py` does and why. It also concerns `hummingbot/strategy_v2/executors/order_executor`, a few lines in the orchestrator and three connectors. After a kill the ladder says what it sees and waits for a person.

Guideline: take things away. Where a case is rare and the ladder cannot be sure, it stops placing and says so. It never guesses, and nothing here has to be perfect after a kill, because the owner looks at it.

## L1: placing

**R1. One order per executor.** `OrderExecutorConfig.single_order`, default False: then everything is as today, for all users of the executor. True is allowed only for spot with a fixed price, LIMIT or LIMIT_MAKER, not for Gateway, and is set only by the two action builders of the ladder, exits included.
With True:
- The executor calls the strategy for an order at most once in its life. It notes the attempt before the call and keeps the client order id to its end, also in custom_info after the order has gone.
- Price and amount are exactly `config.price` and `config.amount`. No repricing, no slippage, no retries. The connector refuses such an order if its own rounding of now would change the price or the amount; that is a refusal like any other. Other orders are rounded as today.
- One function ends it, for a fill, a cancel, a refusal, an order that the tracker has dropped, and a stop: POSITION_HOLD if anything has filled, else FAILED after a refusal and EARLY_STOP after a cancel. Each fill is held once; late fills are awaited as today.
- An order of unknown outcome is no end. The executor keeps it, and its rung stays occupied.
- The preflight of the orchestrator takes the amount as it is or drops the action. It does not resize it. A drop is told to the controller like a refusal.

**R2. One planner.** In each cycle in which the ladder may create, it computes the full plan of a side from the purse, the wallet, the ceiling, the rules, the prices and the settings of now, with all eligible rungs in the weights, the occupied ones too. A rung is occupied while an executor of it has not ended. Missing rungs of this plan are placed, each with its own share and together no more than the free money. The share of an occupied or waiting rung is never given to others. The compression of today for the smallest order stays, nearest rung first, after equal prices were merged; the weights count over what is left then.
Gone: pinned amounts, the separate repair planner, the resize and dust thresholds that only served it.
When a rung is owed:
- after a refresh wave, as today;
- after its order was refused, dropped, or cancelled by somebody else than the ladder: owed at once, but see R3;
- after a partial fill and an end: the fill is booked first, then the usual rules after a fill hold (cooldown of the side, refresh of the other side);
- after a full fill: as today;
- after a cancel that the ladder has asked for: only by the refresh or stop that asked.
Owed is a property of the rung and does not end with a wave.

**R3. Pace.** Each rung, and each exit, has a time before which it is not tried again. It starts with every attempt, survives refreshes and waves, and is `reconcile_retry_seconds` for the first `reconcile_max_attempts` attempts, then doubles up to 15 minutes, with one warning when it starts to double. A rung that waits for its time keeps its share. What counts as an attempt: an order that was sent, and an action that the preflight dropped. What does not: a disabled side, a settling connector, money that was missing before anything was proposed, and a veto of the last look (R6). The count goes back only when the exchange itself shows the order as open or filled. That it has received the request is not enough.

**R4. Rungs by their real price.** Before the shares are made, the configured prices of a side are rounded by the step of now. Equal ones are one rung with the sum of their weights and the id of the first; one warning says so, again only if it changes. A rung whose rounded price is not positive, or overlaps the other side, is left out. With `passive_order_placement` a buy has to be below the best bid and a sell above the best ask, at the rounded price. The amount is capped by the largest amount and the largest value of the rule, then rounded down, then checked against the minimum. What is over stays idle.

**R5. One mode per side.** A side is in exit mode if `out_of_range_action` is market_exit, `passive_order_placement` is on, as today, the side is enabled, and both the confirmed regime and the price of now are beyond the same edge. Entering it cancels the ordinary rungs and waits for their ends, for the booking and for a balance after it (R8); then one exit is placed: a LIMIT order at the rounded outer edge, which may cross, with the caps of R4 and the pace of R3. The test of R4 for passive prices is for ordinary rungs only. Leaving it cancels the exit in the same way before ordinary rungs come back.

**R6. A switch and a last look.** With `enable_buys` or `enable_sells` off nothing new is placed on this side; what rests is left or cancelled as `cancel_disabled_side_orders` says, an exit too: this goes before R5. When the side is enabled again, an order that does not fit the mode of then is resolved first. An action that was not sent within two cycles is void. Right before the call the executor asks the controller once: is this side enabled and still in the mode of the plan, is there no pause, is the rounded price still the planned one, and does it still pass the test of R4 with the prices of now? If not, it ends as not sent. What the market does after this look is accepted.

**R7. The watch over missing prices** runs in its own small step before all conditions for readiness. If `cancel_orders_on_market_data_hard_pause` is on, it asks each executor of this ladder once to stop, after `max_market_data_unavailable_seconds`. From then on the executor alone repeats the cancel, at most once a minute while prices are missing. The step does nothing else.

## L2: books

**R8. Fresh balance.** A connector can give a number for the last balance that it has applied and that was asked for after a given moment (`balance_generation`, optional). The refresh of the other side after a fill, an exit, and every cut of the purse wait for one that was asked for after the last booked fill. An older balance neither starts nor ends the time of the overclaim watch. A connector without the number: as today, but the refresh stays owed as long as the plan is empty for lack of balance. After 150 seconds one warning, and the ladder goes on trying.

**R9. One cost function** for a resting or planned order, in the token that it takes: a buy takes value and fee, with the largest of `fee_rate` and the rate with which the connector itself holds money for a limit buy, its taker rate and its lowest default fee included (a connector can name it, `buy_reserve_rate`; else its estimate for a taker); a sell takes its amount, and the fee too if the connector says that a sell can be charged in the coin (`SELL_FEE_CAN_BE_IN_BASE`: crypto_com True, others False). Purse, wallet, share and ceiling all use it. What a cancel will release counts as free only after the order has ended.

**R10. Fees.** A fee is booked in the token it was charged in; a named zero is zero; `fee_rate` counts only if no fee is known. A total that goes down with a later fill gives the difference back. The report of the executor gets the native fees per token, live and after its end, and the state accepts negative totals. A fee in a third token is recorded and debited nowhere.
Not solved: a correction without a new fill, which the connector does not deliver.

**R11. Reseed.** It waits until no order of this ladder is open or unknown, places nothing from then on, lets the time for late fills of R1 pass, books, and waits for a balance that was asked for after the last end of an order and after the last fill, also if nothing has filled. Only then it uses up its token. It claims never more than the target in both forms of the claim, and writes the new fund, the token and the booked amounts of all known executors in one write. The flag that swallows the next cycle is gone.

**R12. Orders of an earlier run.** Their fills are booked when they are seen, by the same function as at the stop, and their entry moves on with the booking. New orders wait as long as such an order is open or unknown, as today. At every start: an entry of `unresolved_orders` that the connector does not follow and that has no recorded end or failure puts the ladder into the waiting of R13.

**R13. After a kill the ladder waits for the owner.** The state gets `run`: an id and a start time, written before the first order may leave. It is taken away by the last booking of a successful stop. If it is there at the start, the run before was killed, or its stop has failed.
Then, always: no new orders, no reseed by itself, no cut of the purse. Orders that the connector has taken over are cancelled and booked as usual. One error line, and the same in the status, says:
- the time and the id of the run that was killed;
- what the purse says, and what the wallet has;
- the trades that the recorder has of this controller since the last write of the state;
- the orders that are still open or unknown.
These lines are help for a person. The ladder decides nothing by them.
The owner has two answers. `after_crash: go_on ID`, a new hot setting: the books stay as they are. Or a new `reseed_generation`: the fund is counted anew from the wallet, by R11, and that answers for the kill too. Neither works while an order is open or unknown. An answer counts for one run id, once.
A state without `run`, so of an older version, counts as a clean stop.

**R14. What the connector knows better.** Two optional values that belong to the balance they came with: the part that can never be sold (webull), which is no sign of an unknown order at the first start; and whether the quote total is complete (robinhood). While it is not, the purse is not cut and no reseed is made.

## Accepted limits
- After a kill a person looks. The list of trades can be incomplete, and says so.
- Two ladders can together claim more than the wallet has. As today; the ladder warns at the start if it can see it.
- The purse journal can lack the last entry after a kill. The state counts.
- The owner's first start of this version: if the bot before was killed, nobody notices, as today.

## Settings
New: `after_crash`. Without a use from now on, but still read: the thresholds of the repair planner. Everything else keeps its name, its default and its meaning. An older version reads the new state and ignores `run`.

## How we know that it is right
For each of the 18 proofs one new test wants the right result, not only the absence of the wrong one: the order that is there in the end, its price, its amount, the purse. Further ones: an exchange that refuses everything for an hour, a partial fill, a cancel from outside, a kill at five moments, a start on a state of today, one run with the settings of the owner's nonkyc ladders without any fault, compared order by order with the version before.
Tests of today that want pinned amounts, the end after ten attempts, or an executor that sends again, are replaced and named in the report.
