# Test disposition for the staged merge

Every test that fails on the staged merge is listed here with its class and the phase that clears it.
The gate deselects exactly these tests (`test/upgrade_quarantine.txt`); every other collected test must pass.
The list may only shrink, and it must be empty before the last engine batch (HB-6).

## How the classes were found

The same test groups were run in the same environment on three trees: the fork tip (`nonkyc`), pristine
upstream v2.18.0, and the staged merge. A test that fails on the merge is:

- **pre-existing at the fork tip** when it also fails on the fork tip;
- **fails in upstream v2.18.0 alone** when it fails in pristine upstream (and is not in the fork tip run);
- **new in the merge** otherwise: a staged rule contradicts what one side's test expects, or the merged code
  is wrong.

## Run totals

| Tree | Group | Result |
|---|---|---|
| Fork tip | hb-collect | 8803 tests collected |
| Fork tip | hb-core | 4 failed, 1836 passed, 4 skipped, 7 subtests passed |
| Fork tip | hb-exec | 435 passed, 4 subtests passed |
| Fork tip | hb-ctrl | 1321 passed, 106 subtests passed |
| Fork tip | hb-nonkyc | 18 failed, 460 passed |
| Fork tip | hb-carry | 29 failed, 910 passed, 138 subtests passed |
| Upstream v2.18.0 | hb-collect | 9144 tests collected |
| Upstream v2.18.0 | hb-core | 6 failed, 2105 passed, 1 skipped |
| Upstream v2.18.0 | hb-exec | 504 passed, 4 subtests passed |
| Upstream v2.18.0 | hb-ctrl | 112 passed |
| Upstream v2.18.0 | hb-carry | 26 failed, 595 passed |
| Staged merge | hb-collect | 11604 tests collected |
| Staged merge | hb-core | 4 failed, 2386 passed, 4 skipped, 7 subtests passed |
| Staged merge | hb-exec | 16 failed, 630 passed, 8 subtests passed |
| Staged merge | hb-ctrl | 38 failed, 1304 passed, 106 subtests passed |
| Staged merge | hb-nonkyc | 19 failed, 459 passed |
| Staged merge | hb-carry | 30 failed, 912 passed, 138 subtests passed |

## Quarantined tests by phase

The list is empty since HB-3.3. Every collected test has to pass now.

Batch HB-1 has cleared all of its entries. This file first labelled them one behind the task brief: the 46 tests listed
as HB-1.1 were cleared by the brief's HB-1.2, the 34 listed as HB-1.2 by the brief's HB-1.3, and the one listed as
HB-1.3 by the brief's HB-1.4; see "Cleared tests" below.

| Phase | Clears | Pre-existing at fork tip | Fails in upstream alone | New in the merge | Total |
|---|---|---|---|---|---|
| **All** | | 0 | 0 | 0 | 0 |

## Not run by the gate at all

- `test/mock`: helpers, not tests.
- `test/hummingbot/connector/derivative/dydx_v4_perpetual`: its packages live in a separate environment file on both sides, and upstream's own test target ignores the folder.
- Live and smoke modules of the exchange connectors, and `nonkyc_auth_test.py`: they need exchange access.
- `test/hummingbot/cli/test_engine.py` and `test/hummingbot/client/test_runner.py` (new in upstream v2.18.0): they need the Unix-only `grp` module. They are run inside the built Linux image at rehearsal.
- The top-level `tests/` folder (9 older files): 22 of its tests already fail at the fork tip because they need untracked local config files or attributes that no longer exist. HB-1.1 decides whether to repair or retire it.
- `patches/unapplied/test_hbstratfix_p5_pmm_mister.py.txt` (24 tests): tests the retired `pmm_mister` hardening.
- The four other `.py.txt` files in `patches/unapplied/` (42 tests): the eight classes the brief's HB-1.3 retired; see "Cleared tests" below.

## Notes for the phases

- 99 tests that passed at the fork tip are absent from the staged merge. All are accounted for: 50 were removed or renamed by upstream, 25 cover the AscendEx candle feed that upstream deleted, and 24 are the retired `pmm_mister` tests moved to `patches/unapplied/`.
- HB-3.3, position profit and fees (settled): the fork subtracts `cum_fees_quote` from a position's realized profit in the performance report. Upstream reports the same number without the deduction, under a comment that says it is already net. The fork is right. `PositionHold._process_order` calculates the profit from the quote and base amounts of the orders and never sees a fee; `add_orders_from_executor` adds the fee to `cum_fees_quote` only; the database row has the two in columns of their own, and both are reloaded as they were; and `PositionSummary.global_pnl_quote` subtracts the fees itself. So the summary stays gross, which the ladder relies on, and the report subtracts the fees once. Upstream's `test_lp_volume_survives_position_hold_archival_and_reload` expects the fee now.
- What HB-3.3 settled for the orchestrator and the strategy base. The audit of both files is in `upgrade/RESOLUTION_RULES.md`:
  - A position from the wallet has its net amount and enters at the current mid price. Its volume, fees and profit start at zero. A price that is missing, zero, not a number, or whose lookup raises an error is no price, and the seeding is tried again on the next tick. The same check now guards the initial positions of the configuration. Upstream created them once, with whatever the price was.
  - One source for each controller. Configured initial positions replace the rows of the database, as upstream wants, and the wallet is not used then. The wallet is not used either if the controller already has a position in that market, also a flat one. The controllers wait at the start-up gate until every configured position exists, and until then the strategy itself creates no executor either. An entry in a market that the strategy does not have is skipped with a warning, because its price may never come. If a controller has no other entry, its saved position and the wallet count as if there were no configuration.
  - Several configured entries for one position are added up, with a warning: a spot market has one position, a perpetual market one for each side. Before, only the first got the fills, and at the stop the row of the second replaced its row.
  - Coins from the wallet are given to one position only. A controller gets no more than the available balance less what all positions, also those of other controllers, have of the asset. The available balance is also what the controller measures. It can be less than the total, because of a balance limit or because an order from before the start is still open. In the second case a controller can get less than there is, but never coins that another position has.
  - `store_executor` keeps an executor that cannot be written, whatever its type, and the next store action tries again. It logs the first failure of each executor and then at most one line every five minutes. A bot-level stop has no second try: the log names each executor and each position that was not stored, the position with its amounts.
  - `generate_performance_report` updates the positions first, as `get_all_reports` does. An executor counts as added to a position only after it has been added. An error used to mark it first, and its fills were lost. An error of one executor no longer keeps the others from being added, and no longer keeps another one from being stored. The report still fails then, because it would be wrong.
  - Every read of an executor during a bot-level stop can raise. The error is logged, and the others are stopped and stored. If the forced stop of an executor raises, the orchestrator asks it once more for its filled orders, holds them, and ends its control loop. Another fill counts as progress and extends the wait. It is seen in the amount the orders have filled, because a position executor that will hold its position, XEMM and arbitrage report a filled amount of zero. The limit of 30 seconds is measured with the clock, not in polls: the clock is read before every sleep, after the executors were read, and the last sleep takes only what is left. If an executor has ended as a held position but cannot make its report, its held orders still reach the position; its own record is missing, and the log says so. That needs none of the values of the report, so it does not matter which of them is missing or not valid.
  - An executor whose configuration has no time could trade, but neither report nor be stored. The configuration fills in the time only if it is given as `None`, not if it is left out. `create_executor` sets it now.
  - A bot-level stop of XEMM and arbitrage: neither their early stop nor their forced stop cancels every order or looks at what has filled, and a held position has one market. The orchestrator now does the rest after the wait. It looks up the orders whose messages were missed, asks to cancel each one that is still open, and ends the executor as a held position if anything has filled. Each of the two markets then gets a position with the orders placed there, also those that failed and were replaced. The same split is made when `early_stop(keep_position=True)` ends one of them. A trade that completes during the wait stays COMPLETED. The record of the executor does not name its orders; the two positions have their amounts. Since HB-7.3 it has the volume and the fees of both.
  - Two rows for one spot pair of one controller, a BUY and a SELL, are both loaded, with a warning that names the controller, the pair and both amounts.
  - The fee of a held liquidity executor was in the fee total twice, once from the executor and once from its position. It counts once now. The profit was right before.
- A zero barrier (decided in HB-3.1): upstream rejects a zero stop loss, take profit or trailing stop when the config is built, and that check stays. `controllers/directional_trading/ai_livestream.py` lifted a zero to its floor afterwards, so it raised instead. It now applies the floor to the volatility factor, before any barrier is computed from it. `None` still means that there is no such barrier. The only other controller that scales its barriers, `dman_v3`, already puts a floor under its multiplier first.
- What HB-3.1 settled for the position executor (`hummingbot/strategy_v2/executors/position_executor/position_executor.py`):
  - The rules for a lost order below hold for its entry, close and take profit orders. The helpers they need moved from the order executor to `ExecutorBase` unchanged, so there is one version of them. The close order waits for a take profit order that is lost or that the exchange has not confirmed yet, also on a perpetual market, because it cannot be cancelled then. The 15 seconds a close order waits for a cancel start when the cancel is asked for, not before. An order whose creation event was missed is looked up in the tracker on every tick, also while the executor is running. A completion event that reports more than the order the executor still has counts, if the connector does not find the order, also for an order that had ended; the fee of the missing part is then unavailable. The order is still for the amount that was asked for, so a lost order is kept if the event leaves a part of it open. The executor remembers the amount and the price it asked for, so this also holds for an order it never got from the connector; one that is only among the lost orders is looked up there. A late answer "filled" does not complete a lost close or take profit order either: only its fills count, and another order closes the rest.
  - An entry that ends with a part of it filled stays as the position: it is protected by the barriers and not placed again. Before, the executor forgot the fill and bought the full amount once more. The entry price is the price it was filled at as soon as there is a fill. The price of a maker entry follows the market, and a stop loss measured from that never triggered. If the part is below the exchange minimum, no barrier but the time limit acts on it; without a time limit the executor waits until its controller or the bot stops it, and then holds the part. While there is no price, the activation bounds neither place nor cancel an order, so they no longer keep the time limit from acting.
  - An entry can get a fill after it was cancelled and replaced. Its replacement is cancelled then, and no other entry follows. The same holds when the exchange calls it filled and its trades are still missing: it counts with no amount until they arrive. No entry is placed in the tick in which the time limit acts.
  - What take profit and earlier close orders have filled counts as closed, so the next close order is only for the rest. A take profit order that is for more than the rest is cancelled, also when the rest is below the exchange minimum or there is no price.
  - A close or take profit order can fill completely and still leave a part of the position, because the balance did not cover it or because the entry got a late fill. The part is closed by another order, and held if the retries are used up. Whether it is large enough for that is decided when the order is placed and once more, at the price of that moment, when it has filled. Before, the executor ended there and the part was in no record. What an order closed that the exchange calls filled is not ordered again while its trades are missing, neither by a close order nor by a take profit order, also if the order had ended before, or if only a completion event says so. It is no longer part of `amount_to_close`. If nothing else is left, the executor ends. Its profit then values that order at the average price of its known trades or, without one, at the price it asked for; its volume and fees count only known trades. Trades that arrive after the end are in its own totals only as long as the connector still finds the order.
  - The profit of an executor that has ended never follows the market. A fill of its entry that is reported after the end has no profit if nothing was closed, only its fee. Otherwise it is valued at the price at which the position was closed.
  - Running out of retries never ends the executor while an order can still fill. It is cancelled first, and the executor waits for the connector's answer. What has filled then ends as a held position, and FAILED means that nothing has filled. The same holds for a remainder below the exchange minimum.
  - The orders of a held position are all those that executed anything, each once.
  - HB-3.1b, a forced stop: before it cancels and records, the executor looks up every order whose messages it has missed, among the active, the cached and the lost orders of the tracker, and also one that the exchange has not confirmed yet. It only reads the tracker. An open order it finds is cancelled like any other. `ExecutorBase._find_in_tracker` is the lookup, and `_attach_missed_orders` the hook that `force_stop_with_position_hold` calls. The order executor does the same, and also records a fill the connector has of an order that had closed.
  - HB-3.1b, a close or take profit order that is almost filled: the tracker reports it as completed when less than about a billionth of it is missing, whatever the exchange has said. It counts in full only if the exchange calls it filled. If it failed, what it executed counts: another order closes the rest, or the rest is held if it is too small to trade. If its state is unknown, it is kept like any other such order. A rest below the smallest quantity step still counts as complete. If the connector no longer finds the order, the completion does not come from the tracker; it counts in full then, as for an order that is missing more than that.
  - Not settled, because the file is outside this phase: `get_levels_to_execute` in `hummingbot/strategy_v2/controllers/market_making_controller_base.py` pauses a level for `executor_refresh_time` when its last executor ended as FAILED with a `terminal_failure_reason`. An executor with a filled entry now ends as POSITION_HOLD in that case, so its level is not paused and can buy again on the next tick. `pmm_simple`, `pmm_dynamic` and `dman_maker_v2` use this method. The live ladders do not. The filter would have to accept both close types.
  - No take profit limit order is placed in the tick in which the time limit closes the position, and a take profit order that is renewed is replaced only when its cancel is confirmed.
- HB-3.3, a saved position goes back into its own row (HB-2.3): `ExecutorOrchestrator.store_all_positions` looked for the row by controller, connector, pair and side. A spot position that had changed sides since it was loaded was therefore saved as a second row, the old row stayed, and the next start loaded both: every fill up to the last restart then counted twice in volume, fees, profit and amount. `PositionHold.stored_id` now keeps the ID of the row, and `MarketsRecorder.update_or_store_position` looks for that ID first. A database that already has a BUY and a SELL row for one spot pair keeps both, because the rows do not say which one is stale; HB-3.3 logs a warning. A new position without a row is still saved over a loaded one of the same controller, pair and side, but since HB-3.3 the wallet no longer adds one next to a loaded position.
- HB-3.3, what else HB-2.3 changed in `hummingbot/strategy_v2/executors/executor_orchestrator.py`, because a fill was lost or counted twice there:
  - A flat position is saved under the side it is held under. It was always saved as a BUY, so the closed short of a hedge and a new long shared one row, and one of the two was lost at the next start.
  - Known weakness, left as it was before the merge: the amount columns of a saved position keep six decimals and cut off the rest, so a restart can change its entry price, and with it the profit, by what the seventh decimal is worth. For a large amount of a cheap token that is more than a rounding error. The fill records keep six decimals too; only the held orders in the record of the executor have the full amounts. No column is added for it, and the difference is neither booked as profit nor stored elsewhere.
  - `store_executor` updates the positions before it stores the executor. An executor that was stored before any report had been made was counted by nothing afterwards. If the update fails, the executor is not stored yet.
  - `store_executor` does not store an order executor while it is stopping, nor in the first 300 seconds after its end if it has placed an order. The strategy stores the executors with the oldest creation time first, so one with an old order was stored on the next tick, and a fill reported after that reached no position. The tracker takes such a fill for 30 seconds, and a connector searches the trade history every two minutes. The strategy asks again on every tick; until then the executor stays in the reports.
  - The held orders of an order executor are read again for every report, and `PositionHold` counts only what is new of an order. The order executor goes on listening for fills after it has ended, because the tracker takes them for another 30 seconds. All other executors are still read once.
  - The orchestrator does not wait for late fills when the bot stops: `store_all_executors` stores every executor at once. Since HB-4.3 the order executors go on listening after that until the connectors are gone, and `store_late_fills` brings the rows of the executor and its position up to date. When an order executor is dropped, by a stop or by `store_executor`, `stop_awaiting_late_fills` removes its last listener. That must not be left to the garbage collector: `PubSub.c_trigger_event` looks for dead listeners only before it calls them, and calls one that dies in between without a check, which can crash the bot. `PubSub` itself is unchanged.
  - A position without a price (no order book, an empty one, or a price of zero) has an unrealized profit of zero in the reports and in its row. It was valued at a price of zero before, so an empty order book showed everything that was bought as lost. When the lookup raised an error, a report failed and a stop did not save the position at all; the executor it came from is not counted after a restart, so its fills were lost. A running order executor treats a missing price the same way.
  - The position that already has an order of an executor is looked for only in the market of that executor. Two markets can use the same client order ID, and the fills of the second one were then added to the position of the first, or left out.
  - An order can get another quote amount for a trade that was counted before, because an event tells only quantity and price and some exchanges round. The difference changes the entry price, or the realized profit if nothing of that side is open any more. It changed only the volume before.
  - When the recorder could not write an executor, `store_executor` dropped it from the reports all the same. HB-3.3 keeps it for another try, see above.
  - The held orders name their fee as a JSON number, as `InFlightOrder.to_json` does for every executor. It keeps about 16 digits.
  - However often a report is made, volume, fees and total profit are the same. How the total is divided into realized and unrealized profit can depend on the order in which the fills became known, for example when a late fill follows a sale.
  - Known weakness: a fill that is reported after the executor was stored, which is 300 seconds after its end at the earliest, or after the bot stopped, reaches no position. The recorder still stores the fill itself. HB-5 reduces this in the NonKYC connector, which will not finish an order while fills are missing. Also left as it is: `store_executor` still accepts an executor of another type that is shutting down.
- The profit of a running order executor (HB-2.3): `net_pnl_quote` was always zero, so the fees and the price change of its fills appeared only once it had ended. It is now the value of the fills at the mid price less their cost and the known fees, and zero again once a position has them. `is_trading` stays False as before, because the controllers refresh and stop only executors that are not trading.
- HB-3.2 and HB-3.3, a fee that has no conversion rate (since HB-3.1 the held orders of the position executor follow the same rule as those of the order executor): `InFlightOrder.cumulative_fee_paid` logs the error and returns the part it could convert, which is zero for a single such fee. The recorder stores such a fee as unavailable. Since HB-2.3 the order executor names no `cum_fees_quote` in `custom_info` then, and its held order has no `cumulative_fee_paid_quote` but the part it could convert, as `known_fee_paid_quote`, with a warning. It converts the fee of each fill once, by the rule of the recorder and at the same moment, when the fill is reported: neither a later rate nor the time of a report changes anything, and a fee that had no rate then stays unavailable. Each charge of a fee is converted on its own, so one without a rate does not hide the others. Since HB-3.2 the held orders of grid, DCA and TWAP follow the same rule. What the liquidity executor stores was not changed or checked. The fee total of a position, of a report and the public `cum_fees_quote` of every executor must be a number, so there only the known part counts.
- What HB-3.2 settled for grid, DCA, TWAP, XEMM and arbitrage. The audit of each file is in `upgrade/RESOLUTION_RULES.md`:
  - The rules for a lost order below hold for all five. They use the helpers of `ExecutorBase`, and there is no second version of them. What the executors share moved there from the position executor: ending at the retry limit (`_end_at_retry_limit`), ending as a held position (`_stop_and_hold_fills`), and the list of the orders that executed anything (`_collect_held_position_orders`). An executor names its orders with `_current_orders` and `_orders_with_fills`.
  - Grid, DCA and TWAP at the retry limit: an order that can still fill is cancelled, and the executor waits for the answer. What has filled ends as a held position, and FAILED means that nothing has filled. While an executor shuts down, the limit counts only when no order can fill any more.
  - XEMM and arbitrage trade on two markets, and a held position has one connector and one pair, so they cannot hand over what they hold by themselves. At a bot-level stop the orchestrator does it for them since HB-3.3, see above. Past the limit they place no more orders. If something has filled or can still fill, they stay, with a warning every 30 seconds, until the hedge completes or the bot stops. Before, they ended as FAILED with one leg open.
  - A forced stop of grid, DCA and TWAP looks up every order whose messages were missed, as HB-3.1b did for the position executor.
  - A held grid also has the orders of its completed rounds, because the orchestrator takes the volume, the fees and the profit of a held executor only from its position. The executor itself reports the same volume and fees as that position.
  - What a completed round of a grid has left open, because it is too small for an order or because a fill was reported late, is a part of the position of the grid. It is closed or held with it, and is not a realized loss. The fill counts once, in the stored record of its order.
  - What a failed or cancelled order had filled still counts. The next order of a TWAP slot, of an arbitrage leg, for a hedge of XEMM, or to close a grid or a DCA is only for the rest. A DCA level or a grid level whose open order ended partly filled gets no second one.
  - A TWAP maker order that rests for too long keeps its slot until the exchange has confirmed its cancel. Only then is the next one placed, for what is left. If it fills first, there is no next one. What the exchange calls filled counts in full against the budget, also before every fill is reported.
  - A lost maker order of XEMM is neither cancelled nor replaced. If it fills after all, it is hedged, although no event says that it is complete. A maker order is hedged once, whoever finds out first.
  - XEMM and arbitrage name an order by its connector and its ID. Some connectors only count up from the time, so both exchanges can give the same ID. Both executors also count a fill that only an event reports, and a leg is complete only when nothing more of its order can fill.
  - A fee of grid, DCA and TWAP is converted once, at the rate of its fill, as in the record of the fill. The part of it that cannot be converted is left out, and the held order says so. Since HB-7 the same holds for XEMM and arbitrage, in their own reports and for what they hand over as held positions.
- What HB-4.1 settled for the message format and the stored data. The audit is in `upgrade/RESOLUTION_RULES.md`:
  - A stored executor that cannot be read is set aside by `MarketsRecorder.get_all_executors` and `get_executors_by_controller`. The log line has its ID, the reason, its type, controller and close type, and its profit, fees and volume, because the reports leave these out. The record stays in the database unchanged, and the line comes again at every start. If the executor held its position, the position has the amounts, so nothing is missing from the totals then.
  - At the start a connector gets the exchange IDs of the 2,000 orders that changed last and of up to 2,000 that have not ended (`MarketsRecorder._exchange_order_ids_that_can_fill`). It got the 2,000 oldest before, so in a larger database a missed fill of a recent order was not recorded after a restart. A fill that is already in the database is still recorded once, because its key is unique.
  - The API can rely on the fields that `test_status_stop_and_heartbeat_keep_their_fields` pins. New fields may be added, and a reader must not need them.
- What HB-4.2 settled for the stop of the bot:
  - `TradingCore.stop_record` says how a stop went. The status reply has its fields once a stop has begun, and until the next start: `bot_run_id`, `stop_complete`, `cancel_failures`, `in_flight_orders`, `errors` and `bookings`, which HB-4.3 fills. The status code and the text are as before, and the strategy is still cleared before the orders are cancelled. The `status.json` of the engine without MQTT has the same fields under `stop`.
  - `stop_complete` means that the stop hook, the cancellation of the orders, the removal of the connectors, the stop of the clock and the stop of the recorder have all returned. It does not mean that no order is left: a reader has to look at `cancel_failures` and `in_flight_orders` too. Orders that a stop was told to skip are only in `in_flight_orders`.
  - A connector that is stopped closes its connections in tasks of its own, and its `stop` returns before they end. The stop waits for these tasks, and for those that the connector and its order book tracker had and have cancelled, also if they did so before the stop, because the connection was lost: one of them closes the websocket of the order books. `OrderBookTracker.stop` keeps the ones that have not ended for this. The stop also cancels the network monitor of the connector until it has ended, because one that is just stopping the network survives being cancelled and would start it again. All this takes up to 15 seconds for each connector. If it takes longer, the stop is not complete, and the next stop waits again.
  - If closing a connection raises an error, the task only logs it. So the stop calls `stop_network` once more when the tasks have ended, and also closes the websocket of the order books again. It notes that websocket just before and just after the connector is stopped, because the order books can connect again while the stop waits, and they let go of a websocket before they close it. Both do nothing if everything is closed. If they raise an error, the stop is not complete, and the next stop tries again.
  - If the stop hook, the end of the strategy, the removal of a connector, the stop of the clock or the stop of the recorder fails, the stop goes on, so the orders are cancelled all the same, but it is not complete. The next stop makes up for it. It cannot for the hook, because the strategy is gone by then, so that stop never becomes complete. Before, an error in the hook ended the stop with the strategy still in place and its orders open. A synchronous stop still answers with status 400 then.
  - A connector that could not be stopped, or that has not closed its connections, can still report fills. It stays registered then, and the recorder stays with it until the next stop. The end of the run is written all the same, because the process can end before there is another stop. The next stop writes it again.
  - The recorder keeps the creation, a fill or the end of an order that it could not write, because the order tracker reports each of them only once. `MarketsRecorder.write_missed_records` writes them in the same order before the recorder stops. The times, the fee at the rate of the fill and the order are those of the first try, so a fee that was unavailable then stays unavailable. This also holds if a connector reports the same thing again before the stop: NonKYC looks in its trade history for trades that are not in the database, and by then the rate has changed. If a record still cannot be written, or the end of the run cannot, the stop is not complete, `errors` says what is missing, and the recorder stays for the next stop. The end of the run is written also if such a record cannot be. A creation that is already in the database is not written again, and is not kept.
  - Known weakness: the recorder keeps such a record in memory only. If the process ends before it can be written, for example with `exit -f`, it is not in the database.
  - Known weakness, from before the merge: a funding payment or a change of a liquidity position that cannot be written is only logged. The owner uses neither.
  - Whether an order has ended is what the connector tracks, not the answer to the cancellation. The stop waits up to 6 seconds longer for orders that are still tracked, because the tracker waits 5 seconds for the trades of a filled order. A lost order counts as still tracked, because it can still be open. If a connector cannot be read, every order it was asked to cancel counts as open, the orders in its other list, `limit_orders`, are in `in_flight_orders`, and an exit is refused. This stays so after a stop has removed the connector, also if that stop was told to skip the orders.
  - NonKYC confirms a cancellation at once, and a trade from the moment before can be reported later. The stop therefore keeps the connectors and the recorder for up to 5 seconds while a tracker has an order that ended in the last 30 seconds without being filled completely. This is so after most stops of a ladder, so they take that much longer. The recorder stores such a trade, and since HB-4.3 the ladder books it too. A trade that is reported later still is recorded by the next run, because the connector looks three days back in the trade history when it starts.
  - Stop, exit, `TradingCore.shutdown` and the engine take the same steps. An exit now also removes the connectors. An exit that could not cancel every order names those orders and keeps the connectors and the recorder, so that it can be repeated. It is also refused if something could not be closed, or if an earlier stop has left orders and has removed their connector. `exit -f` ends the application in every case.
  - The connectors are closed one after the other. Each one stays with the recorder until its connections are closed and its messages are read, and `in_flight_orders` is read again just before it is removed. An order that fills while this or another connector is being closed is recorded and does not count as left.
  - Before a connector is stopped, it gets up to 6 seconds to look at the messages that it has already received, because one can be a trade. NonKYC pauses for 5 seconds after a message that it cannot read. If messages are left when its connections are closed, also those that came in during that, the task that looks at them runs once more for up to 6 seconds. If some are left even then, the stop is not complete, `errors` says how many, and the next stop goes on with them.
  - A second stop waits for the first one and goes on with its record. A start in the middle of a stop is refused, also if that stop still waits for another one, and so is one after a stop that was refused or interrupted and has left a connector, the clock or the recorder open: the new run would write under the identifier of the last one. Another stop closes them. A stop counts from the moment in which it is asked for: `stop`, `exit` and the double CTRL + C, which now calls `exit`, start a task, and `TradingCore.announce_stop` tells the core of it at once. The synchronous stop over MQTT, which has a thread of its own, does the same. Before, a start could get in between until the task had begun.
  - A stop ends a start that still waits, for example until a connector is ready. Such a start went on after the stop and called the bot running. `start_strategy` runs in a task of its own for this. A strategy whose start did not finish is taken off the clock like a running one.
  - A start can also still wait in `start_check`, for example for Gateway, before the core knows of it. `TradingCore.stop_count` counts every stop, also a direct `TradingCore.shutdown`, and `start_check` gives up if the number has changed since the start was asked for. `start` and the synchronous start over MQTT pass the number of that moment on, because `start_check` begins a moment later, and a stop of an idle bot is over by then. A start that is asked for after the stop is not affected.
  - The engine without MQTT drops a requested `status.json` that is not written when the stop has ended, and writes none for a later request, so that nothing replaces the last one.
  - A synchronous stop still has 30 seconds. When they are over, `call_sync` cancels `stop_loop`, and the stop does not go on in the background. The orchestrator alone may wait 30 seconds. `errors` says then that the stop was interrupted, and a second stop command does the rest. The asynchronous stop has no such limit.
  - Four older tests were adapted, and what they assert was not changed. The connector in `test_trading_core.py::test_cancel_outstanding_orders` answered a cancellation with nothing, and now answers with results like a real one. The one of `test_trading_core.py::test_shutdown` has a `stop_network` that can be awaited, and no order book tracker. `test_exit_command.py` uses a real `TradingCore`, because the steps are in there now. `test_trading_core.py::test_shutdown_with_metrics_collectors_cleanup` keeps its own reference to the clock, because a stop now always lets go of the clock, also of one that never ran.
  - Known weakness: Gateway cancels nothing when the bot stops, so its open transactions are in `cancel_failures`, and an exit needs `exit -f` until they have ended.
  - Known weakness: when its user stream ends, also at a stop, `nonkyc_api_user_stream_data_source.py` starts a balance request and a comparison of the open orders in tasks that nobody holds. The stop does not wait for them. They only read: they place, cancel and record nothing.
  - Known weakness, from before the merge: a synchronous start over MQTT that takes longer than 30 seconds is cancelled, and `start_check` leaves its flag `_in_start_check` set. The bot then refuses every start as "already running" until its process is started again. In `start_command.py` HB-4.2 has only added `stop_count` and its comparison.
- What HB-4.3 settled for the last fills of a ladder:
  - `StrategyV2Base.on_stop` takes its steps in this order: no new action is carried out, the control loops of the controllers end, the executors stop and their orders are cancelled, every controller books its last fills, and then the prices stop. Before, the ladder booked first, from the last report it had been given, so a fill that came while its orders were cancelled was in the database but not in its books.
  - An executor that is running when the stop begins places no order any more, neither its first one nor one in place of an order that has just failed (`ExecutorBase.is_paused`). Without this it could still place one while the stop waits for the control loops. The orchestrator ends it a moment later, and what an executor has to do to shut down is not affected. This begins when the stop is asked for (`StrategyV2Base.begin_stop`, called by `TradingCore.announce_stop` and `TradingCore.stopping`), because `on_stop` comes later: in a task of its own, and after another stop that still runs.
  - A stop waits up to 5 seconds for the control loops (`controller_stop_timeout`), cancels those that go on, and waits up to 5 seconds more. A loop that survives even that is named in the log, and the stop goes on without it.
  - `ControllerBase.finish` is the last step of every controller. The strategy calls it once, also if the loop has raised an error, was never started or does not end, and it calls `on_stop`. The loop itself does not call `on_stop` then. A controller that is stopped while the bot runs, for example by its kill switch, still calls `on_stop` at the end of its loop, and gets `finish` when the bot stops. The ladder is the only controller that overrides `on_stop`.
  - `finish` gets every executor that the stop has found, also those that were stopped by force, with what the connector knows of their orders at that moment. If a controller keeps books (`keeps_books`, only the ladder), the strategy first waits up to 5 seconds while an order has ended a moment ago without being filled completely, or is still open. This is the wait of HB-4.2 at an earlier point. The one of HB-4.2 still follows, so the stop of a ladder takes up to 5 seconds longer.
  - An order can still fill after `finish`: while the core cancels what is left, while it waits for late fills, and while the connectors are closed. After each of these steps, and when a stop is interrupted, `TradingCore` calls `StrategyV2Base.book_late_fills`. If the executors of a controller that keeps books report something new, it gets `book_late_fills` with all of them, and the entry in `bookings` is brought up to date. The ladder books the difference to what it has booked before, so it counts nothing twice, and `on_stop` is not called again. A result that was `failed` stays `failed`. An error in this step is in `errors` and does not keep the bot from stopping. Once the connectors are gone, `stop_awaiting_late_fills` ends it.
  - The rows of an order executor and its position get such a fill too. The position goes into the row it already has, also if the fill has turned it to the other side; `MarketsRecorder.update_or_store_position` returns the ID of the row for this. A position that cannot be written is tried again after the next step of the stop. When the clock has let go of the strategy already, the row gets the time of the computer.
  - The same two rows get what an order of an earlier run has filled since, although no executor has that order any more (`ExecutorOrchestrator.store_fills_of_earlier_orders`, at the steps of the stop at which the ladder books it). The row of the executor names the trades that it has, and only the others are added, so a trade counts once in whichever run, also if the state of the ladder could not be written. An executor that had ended without a trade becomes a held position by this.
  - While the bot runs, the strategy archives a closed executor beyond its buffer only when its controller has booked all of it (`ControllerBase.has_booked`). No report has it after that. A ladder that was stopped alone, for example by its kill switch, books nothing until it is started again or the bot stops, so its executors with something new stay until then.
  - An executor adds up the fills of every order that it has had. The last booking takes these amounts and not those of the live order, which leaves out the orders before it. While the bot runs, the ladder books as before.
  - An order that can still be open is in the state of the ladder under `unresolved_orders`: its connector and ID, its executor, what is known to have filled of it (`filled_base`, `filled_quote`, and the IDs of these trades in `trade_ids`), and what was booked of its executor (`booked_base`, `booked_quote`, `booked_fees`). It is written together with the fills. The next start names these orders in a warning and in the event `range_ladder_orders_left_open`. A state without this key loads as before.
  - The connector takes over such an order at the next start, but no executor has it. When the bot stops again, the ladder books the trades of it that are not in `trade_ids`, under the executor that the order had, in the same way and the same commit as the fills of its executors. The later steps of the stop repeat this like every other booking. The order then stays in the state, with the new amounts, as long as the connector still tracks it as open or lost, or cannot say so. The others are dropped, except those that the connector does not know at all (HB-9.1). While the bot runs, the ladder does not book them, because its booking during trading was not to change; it also places no new order as long as one of them is open. If the ladder has corrected its ledger to the wallet in the meantime (a re-anchor), what that has already taken off is not taken off again. A re-anchor counts only for a trade that came before it, by the time of the trade: a withdrawal that the ledger has followed does not pay for what the order fills later. That goes by the list `reanchor_events` of the state and not by the credit of the re-anchor, because the credit can have expired by the time of the stop. During trading the credit works as before.
  - Known weakness, two faults at once: a trade of such an order that a connector reports only as an event, after its tracker has let go of the order, is in neither the ledger nor the rows. No executor is left that would keep it.
  - Known weakness, two faults at once: if the position of such an order is written, its executor cannot be written until the process ends, and the order still stays open, the next run adds the same trade to the position again. The ledger is not affected.
  - An entry of `unresolved_orders` that cannot be read is named in an error, and moves to the key `unreadable_orders` with the next write of the state.
  - If the bot is stopped before the ladder has had a price, the ladder reads its state at the stop and books as above. A state that cannot be read makes the result `failed`, and the file stays for the next start, which sets it aside as before. A ladder without a state writes nothing.
  - A fee that cannot be converted: the books of the ladder need a number, and get the estimate from `fee_rate`, as while the bot runs. At the stop it is never less than the part that is known, and the entry in `bookings` names the executors with such a fee under `unavailable_fees`. Without such a fee the field is missing. The state keeps them under `unavailable_fees` too, each with the fee that was booked, also after later runs: the ledger has the estimate for good. This includes an executor that the strategy has archived while the bot ran: the ladder keeps its amounts for the last booking. The fee of an order of an earlier run is converted when its trade is reported, as the recorder and the executors do it, so a later rate changes nothing. The purse journal has the same number and no mark, because its format was not to change.
  - `bookings` in the record of the stop has one entry for each controller: `result` (`booked`, `nothing_to_book` or `failed`), `reason` and `unresolved_orders`. A state or a purse journal that could not be written is a failure, after a second try, because no next cycle would repair it. It is also in `errors`, but the stop is complete all the same: another stop could not repair it either. An error in one controller does not keep the others from booking.
  - A stop that is interrupted while the executors stop has booked nothing. The next stop goes on with the same executors and books then. One that is interrupted while it waits for late fills books at once.
  - The format of the purse journal is unchanged. A test shows that a new running total changes the SHA-256 of the file although the sequence number stays the same.
- What HB-7.2 settled for XEMM and arbitrage, with the six rules of HB-3.2b:
  - XEMM knows the price of the hedge, the cost of each leg and the rate between the two quote assets, or it does not: they are None then, also in `custom_info` and before the first price is read, and never zero, an estimate or the number from before. While one of them is missing, it places no maker order and cancels the open one. A hedge does not wait for any of them.
  - A maker order that XEMM cancels stays `maker_order` until the connector says that it has ended. Then it goes to `failed_orders`, without counting as a retry, and only then the next one is placed. `ExecutorOrchestrator._orders_by_market` reads both, so what it had filled is in the position at a bot-level stop. If it fills before its cancel, it is hedged once.
  - The final record of XEMM has every maker order and every hedge: the fees of all of them, and in `custom_info` `maker_filled_base`, `taker_filled_base` and `open_base`, the difference. If a maker order before the last one had filled something, the executor ends as POSITION_HOLD, and the orchestrator has a position for each of the two markets. Its profit is then that of the amount both sides have traded, less all fees. With a single maker order the profit is as before: what the hedge has brought in less what the maker order has cost, and the fees. How a partial fill is hedged did not change: only a maker order that has filled completely is hedged.
  - The final record of arbitrage has in `custom_info` what each leg has traded, in the assets of its own market (`buy_filled_base`, `buy_filled_quote`, `sell_filled_base`, `sell_filled_quote`), and the difference `open_base`.
  - Both executors convert each charge of a fee on its own, so one without a rate hides no other. `cum_fees_quote` has to be a number and has the part that is known. If something is missing, `cum_fees_quote` in `custom_info` is None, as in the record of an order executor.
  - The record of both executors and their held positions read a fee with `_known_fee`, so they have the same number. It is converted when the fill is reported, and a later rate changes neither. A fee that had no rate then stays unavailable. The key of a fee names its connector, because two exchanges can give the same order ID and the same trade ID.
  - Both executors keep an order that the exchange calls filled until its trades are known (`ExecutorBase._has_all_fills`). They can come as long as the connector follows the order, which is 30 seconds. After that, what is known counts, with one exception: an order without a single known trade is waited for until the bot stops. If all orders of a leg together are known to have filled less than was asked for then (`_is_leg_uneven`), a trade was not reported, or the exchange has ended a market order early and calls it filled all the same, as Gate.io does. Nobody can tell the two apart. If they have filled more, a fill of an order that has failed was reported after its replacement was placed. In both cases the trade does not count as complete: the executor ends as a held position with what is known, and a warning says so. A swap through Gateway is one trade, which can be for a little less, so there the first trade is enough. Gate.io, Bitget, BitMart and Coinbase take a market order that buys as an amount of the quote asset, so it can buy less or more than was asked for. Such an order is waited for until the connector lets go of it, and its leg is never called uneven. `CONNECTORS_THAT_BUY_FOR_A_QUOTE_AMOUNT` names them, from what each connector sends in `_place_order`; a new connector of that kind has to be added there.
  - A completion event of a maker order that was lost, or that has failed, starts the hedge only if the order is complete by the quantity step. The tracker sends one for an order that is only nearly complete. `_settle_order` decides about such an order later.
  - The price of a maker order is in the quote asset of its own market. It was that of the hedge, not converted, and was then judged by the converted one. The cost of the maker order is worked out at that price too.

- A lost order (HB-2.2): when the order tracker gives up looking for an order it reports a failure (or a completion, if the order is nearly complete) but keeps it among its lost orders. Later it drops the order without an event and without the reason: cancelled, filled, or once more not found. The connector decides and the order executor waits: while the order is among the lost orders, the executor keeps it, places no replacement and counts no failure. When the connector has dropped it from there, that is the final answer: the executor takes the amounts filled so far, counts one failed attempt and goes on. The executor only reads the tracker and never changes it.
  - The state of a lost order does not release it. The tracker can set it to filled while the order is lost, when the exchange's answer "filled" was still waiting for the fills as the tracker gave up. Only a complete amount, or the connector dropping the order, ends the wait. That answer can also go on after the connector has dropped the order; the tracker then reports the order as completed. It still counts as one failed attempt, unless the amount is complete.
  - The rule has no exception for Gateway. Gateway never looks at a lost order again, so there only the bot-level stop ends the wait. A transaction that Gateway reports as failed is an ordinary failure and is retried. The owner does not run Gateway; anyone who does needs a ruling on this first.
  - A fill that a connector reports only as an event is kept by the executor, by its trade ID, and never written into the connector's order. It counts until the tracker has the same trade, and it counts even if the executor never saw the connector's order.
  - An order that is neither open, nor lost, nor in a final state is kept without a replacement, with a warning every 30 seconds, until the connector learns its end or the bot stops (owner decision D2).
  - An amount counts as complete when less than the smallest quantity step of the trading rules is missing. A connector without a known step gets no such allowance.
  - The tracker does not say why it dropped a lost order. If the exchange answers "filled" before the connector has received the trades, the executor orders the missing amount again. The late trades are still counted. The NonKYC connector does not drop an order then: it stays open until its trades are recorded (HB-5.1), and one "Order not found" ends no order (HB-5.2c, below).
  - What is left for the order tracker or the connector: while an order is among the lost orders, the tracker ignores a late success of its creation request, so the exchange's order ID is not stored. Kraken needs that ID to cancel, so such an order cannot be cancelled by the bot; the executor still keeps it and does not replace it. NonKYC cancels and queries by the client order ID instead.

- What HB-5.1 settled for the fills in `hummingbot/connector/exchange/nonkyc/nonkyc_exchange.py`. The facts it relies on are in `upgrade/NONKYC_CONTRACT.md`:
  - The poll of the account trades reads every page. Its watermark moves only when all pages were read and each row was applied or set aside with a warning, and then to the time before the first request. After a failed page the next cycle starts again from the old watermark. After ten pages the next cycle goes on where this one stopped.
  - The ten pages are for the bulk poll alone. Since HB-5.2c the status of a single order comes with all its trades in one request, so nothing else reads pages.
  - The watermark stays behind the creation of an order whose exchange ID is not known yet, because a trade of such an order looks like one of somebody else.
  - The watermark is saved as the entry `fills-watermark:<seconds>` in the saved list of processed trade IDs, not under a key of its own. The build that runs today takes every other key for an order and could not load the state. In the list it takes the entry for a trade ID.
  - An order that the exchange calls filled, cancelled or rejected stays open as partly filled while its recorded fills are smaller than its `executedQuantity`, with a warning every 30 seconds at most. This holds for the answer to a status request, for a message of the stream and for the answer to a cancel. A difference below the smallest quantity step counts as none. The connector keeps the largest `executedQuantity` reported for an order, so an ending that does not repeat it cannot hide a missing fill. It takes it from every answer or message that names one: also from the list of open orders that comes with the subscription, after a reconnect and in `cancel_all`, and from the answer to the creation. The value is not saved, but the list that comes with the subscription brings it back after a restart.
  - A trade row without a fee, or with a fee that is not a number, is set aside. Before, it was recorded with a fee of zero. The same holds for a trade report of the stream: the fill poll takes the trade from the account trades then.
  - A price, quantity, fee or time that the recorder's database cannot hold is set aside too (from about 9.2 × 10¹² on, which is the year 2262 for a time). Before, the order had the fill and the database never got it.
  - A trade counts for one order only. A row that gives another order a trade ID that is already recorded is set aside, whether the list of processed trade IDs, an order that is still tracked or, for an order that is no longer tracked, the database knows the trade. A fill that was found by a request for one order is now on that list as well.
  - A trade row is also set aside if its market is not the one of its order, or if its quantity is more than what is left of the order. A market buy has no such bound, because the unit of its quantity is not verified. The trades that come with the status of an order are compared and recorded without a wait in between, so the stream cannot deliver a fill meanwhile.
  - An ID of a trade or an order must be a text or a whole number. A list, an object or an empty text is none, and the row is set aside.
  - A message of the stream or an answer to a status request is ignored as a whole if it was taken for one order and names another: another client order ID, another exchange ID, an exchange ID that belongs to another order of the bot, no exchange ID, or another market. The log has a warning, the state and the fills of the order stay as they are, and the polls bring what is right.
  - If two sources name different exchange IDs for an order that is not finished, nobody can say which one is wrong: the answer to its creation, an earlier or later message of the stream, a status answer or a list of orders. The ID counts as unknown then, and the connector's own list of exchange IDs drops it. It is looked up by the client order ID in the next polling cycle, unless a message names it before. An answer to the creation that has an empty ID, or the ID of another order of the bot, is not used for the ID.
  - Before a fill of an order that is no longer tracked is reported, the connector asks the recorder's database for it by its key. If the database cannot be read, the fill is not reported, the watermark stays where it is, and the next cycle reads the trades again.
  - A start looks back six days, but a trade from before the saved watermark (less the overlap) is not recorded again for an order that is no longer tracked. An earlier poll has applied it or set it aside, and the list of the last 5000 trade IDs may have dropped it.
  - A fill that is recorded for an order the tracker has forgotten names the exchange ID of that order.

- What HB-5.2 and HB-5.2c settled for orders whose outcome is unknown, in the same file. HB-5.2 looked for such an order in the trades of the whole account. HB-5.2c asks the exchange for the order itself and has removed that search:
  - `GET /getorderwithtrades/ID` is the only request about a single order. It takes the exchange ID or the client order ID and answers with the order and all its trades. It serves for the status, for missing fills, for an order whose creation has an unknown outcome, for a restored or a lost order, and before a cancelled order is finished. The trades are recorded before the state is used. An answer that names another order, that lacks one of the published fields (`upgrade/NONKYC_CONTRACT.md`), or in which one has a wrong type is not used at all, also if the connector does not need that field. Only a market order may have no price. A single trade row of which the same is true is set aside, the others are recorded, and the order does not finish while a fill is missing. Its `fee` is checked also if the fee was paid in another asset, although only `alternateFee` is used then.
  - The end of a creation is one of three things. *Not sent*: a guard of the connector stopped it, or there was no connection. *Refused*: HTTP 401, or an answer with HTTP 200 or 4xx and one of the published codes 400, 2001, 10001, 20001, 403, 1002, 1034 and 429. Both fail at once. *Unknown*: everything else after sending, for example a timeout, a lost connection, any HTTP 5xx, another code or none, an answer that cannot be read, or one without an order ID. The text of an error is not read for this. The HTTP status counts also if the text after it cannot be read, so HTTP 401 is a refusal then too. A code counts also if the message next to it contains HTML: the shared request code leaves such a text out, so the connector reads the code before.
  - An order of unknown outcome stays open under its client order ID, with the exchange ID `UNKNOWN` and its local hold. It is asked for by the client order ID at once and in every polling cycle. It is not sent a second time, whatever the error says, and no other request is either. Until HB-5.2c an error that mentioned the time had the clock measured and the request sent again at once. The first answer was seen by nobody then, also not by the count of the misses. The clock is measured before every polling cycle anyway, so a wrong one is corrected there, and a request that failed because of it is made again by the next poll. A lost connection still holds back the next order for ten seconds. The type of the error says that it was lost: no text in an answer holds back an order, whether it speaks of the connection, of a nonce or of the time. The pause of two seconds that the fork made after an error about the nonce is removed, and so is the code that looked for such an error.
  - What an order holds is taken off the available balance when it is sent, and not only once the exchange has answered. As long as there is no answer, it is taken off every balance answer and message, too. If the order is refused or was not sent, exactly what was taken is given back. If it has filled or was cancelled before its creation is answered, only what its recorded fills have not spent is given back, and the balance is asked for at once. A balance that was asked for before that is not used for this asset, also if a message of the stream brings another one first. That holds for every order, not only for one that has ended early: the answer to such a request may not have the hold yet. The fills can cost more than the order holds, because its fee was calculated with the default rate, or because it is a market buy, which holds nothing. The difference is taken off when the fill is recorded, unless the balance in use was asked for after the exchange had named the order. If the task that waits for the answer is cancelled, the outcome is unknown.
  - The hold of an order of unknown outcome is taken off every balance answer, with the amount and the fee that were held when it was sent. They are calculated once, before it is sent, and a rate of zero counts as a rate. Both are saved with the order in the tracking state (`nonkyc_creation_hold`), so a restart and a change of the fee rates do not change them. The connector has the recorder save that state right before each creation is sent, because the recorder does so by itself only once the creation is answered. If the database fails then, the log has a warning and the order is sent all the same. The state is saved once more when an order has failed, or has ended before its creation was answered. Otherwise a restart would bring it back, with its hold. The build that runs today ignores the entry. If the entry is missing or cannot be read, the hold is calculated again. The exchange can still be working on the order, and its balance does not have the hold then. Once the exchange has named the order or the order has ended, the balance is asked for again, which is one more request for such an order only. The hold ends with the answer to a request that was sent after that moment, and not before: an answer that is still on its way, or a message of the stream, can be from before the exchange had the order. An older answer that comes after that one is ignored.
  - If the exchange's balance already has the hold, it counts twice until the order is found and the next balance has come. Nothing in a balance says which orders its `held` belongs to, and the account can be shared, so the connector cannot tell the two cases apart. Too little is available then, never too much. The totals are not touched, and the ladder corrects its ledger by the totals.
  - An order that has ended stays ended. If it was cancelled by its client order ID or has filled before its creation is answered, the late answer neither opens it again nor takes its amount off the balance. The connector has a small order tracker of its own for that. The same holds for a status answer that was sent before the end and arrives after it.
  - The exchange can name an order whose creation is not answered yet, or was not before a restart. The order is reported as created then before its first fill and before its end, so the recorder has the order, its fills and its end in this order. The order tracker of the base class reports it only after the fill, and never if the order was cancelled or rejected by then: the recorder had a fill without an order, or nothing at all. An order that was refused or never found has no exchange ID and is not reported as created.
  - An answer to a creation that has an ID but no usable time keeps its ID. Before, the order failed.
  - "Order not found" (code 20002) to the request for an order is a miss if the list of active orders does not have the order either. If the list has it, by its exchange ID or its client order ID, the order is live and its ID is repaired. An order fails only after three misses in a row. The first one counts at the earliest five minutes after the creation, or after the end of a creation that was not answered; five minutes is how long a request can take before it is given up. The last one comes at least five minutes after the first, and in between a bulk poll must have read all trades without finding one of this order. A trade that does not say which order it belongs to can be one of it, so a poll with such a row does not count. So an order that never arrived ends about ten minutes after its creation, and holds its money until then.
  - The count starts over after an error, a timeout or an unreadable answer to the request for the order or to the one for the list, if the list has 3000 entries (the limit it is asked with, 500 until HB-5.3) or one that cannot be read, and if the exchange has reported more executed than is recorded. The order stays open then, with a warning every 30 seconds at most. Every answer, message, list or trade that names the order starts the count over too. One of its two IDs is enough, whatever else is missing or wrong in a message or in an entry of a list. That includes one that says nothing new, one that comes while the list is asked for, a list that was asked for because of another order, and a trade that cannot be recorded, for example because it has no ID. So does a restart. While the creation is still waiting for its answer, nothing counts.
  - An order of which a part has filled does not end this way at all. The fill proves that the exchange had the order, so "Order not found" is wrong. It stays open, with the warning, until an answer about the order says what became of the rest. An order whose recorded fills are complete ends as filled.
  - After a cancel that the exchange has accepted, the order itself is asked for. Only when that answer says that it is cancelled, and its fills are recorded, does the cancel count as done. Otherwise the cancel reports no success, the order stays open, and the next status poll asks again. HB-5.3 has extended this to every other answer to a cancel, see below.
  - The answer "Active order not found for cancellation" does not count towards losing an order, and does not drop a lost one. It asks for the status, and the rules above decide.
  - Inherited tests that expect the old behaviour are overridden in `test_nonkyc_exchange.py`, each with a docstring: `test_cancel_order_not_found_in_the_exchange`, `test_lost_order_removed_if_not_found_during_order_status_update`, and since HB-5.2c `test_create_order_fails_and_raises_failure_event` and `test_create_order_fails_when_trading_rule_error_and_raises_failure_event`, whose answers had no code.

- What HB-5.2c settled besides, in the files of the connector:
  - Fees: the rates come from `GET /tradingfees`, in percent, at most once an hour. If the request fails, or if one of the two rates is missing, is no number, is negative or is 100 percent or more, both last known rates stay. If there are none yet, the defaults of the connector do. A rate of zero is used. Nothing is estimated from past trades any more.
  - Order book: the first update after a snapshot may skip numbers. After it a gap is a gap, and the reorder buffer handles it as before. A snapshot drops the updates in the buffer that it has already. If newer ones are still waiting there, the first update gets no exception, because a number that seems to be skipped can be one of them.
  - HTTP 429 with `Retry-After`: the REST requests of the connector wait that long. Three do not wait but fail as not sent. The price of a creation would be old by then. The request for the time of the exchange (`/time`) measures the clock by how long it takes, so the last known offset stays. The network check (`/info`) must have an answer soon: the exchange has just answered, so the connector counts as connected during a pause and is not stopped. The answers to `/time` and `/info` can start a pause like any other. A cancellation is given up after 15 seconds, so in a longer pause it is not sent, and it is tried again later. Without the header nothing waits, as before.
  - Code 1034, on REST or at the login: for five minutes nothing is sent on REST but cancellations, and one request per minute for the status of an order. The orders take turns. For that minute the status poll runs every five seconds, also while the user stream is alive, which makes it run only every two minutes otherwise. Other requests that need the API key, and the three named above, fail as not sent; the public ones wait for the end. On the user stream neither the login nor a subscription is sent, also if the key is blocked while the connection is being made: the connection is given up, and the next one waits for the end. A stream that is subscribed already goes on. The same holds for the public stream, although its messages do not name the key. If the order book has a gap meanwhile, its updates wait in the reorder buffer, of which the first 50 are kept, and the first update after the pause has it subscribed again; the book stands still until then. A trading pair cannot be added during the pause, and one that is removed stays subscribed until the next connection. The log has an error. Another code 1034 meanwhile starts the five minutes again.

- What HB-5.3 settled for cancelling and for order types, in `nonkyc_exchange.py`:
  - No answer to a cancel finishes an order. Whatever the answer is (one that names the order, one with another ID or none, an empty one, a list, or code 20002), the order is asked for with its trades. It is finished as cancelled only if the exchange calls it cancelled and its fills are recorded. Otherwise the cancel reports no success, the order stays open, and the status poll asks again at once. An order that turns out to have filled ends as filled.
  - An answer that names the order, by its exchange ID or its client order ID, proves that the exchange has it, so the count of the misses starts over. Any other answer proves nothing, and the log has a warning. That includes a refusal that names the order (an error, or a `success` that is not true): the ID in it can be just the one that was sent.
  - If the cancel request fails or times out, nobody knows whether the exchange has got it. Only the status poll is asked for then.
  - `cancel_all` returns one result for each order that the bot tracked when it was called, and true only if its cancellation is confirmed. A cancellation that the stream or a poll has confirmed meanwhile counts too. If the time runs out, what was confirmed before stays true. The state of an order decides whether it is one of them. Before, one of which less than a billionth was left counted as done and was left out, although of a large order that can be a quantity that still trades. An order whose fills are complete, but which the exchange has not called filled yet, gets a cancel too now. The question after it ends the order as filled, and its result is false.
  - Only orders that the bot tracks are cancelled, one by one. `POST /cancelallorders` cancels a whole market, also the orders of others on the account. One function sends it, and that raises a `PermissionError` unless the orphan mode is on (`cancel_exchange_orphans`). `cancel_all_orders_on_exchange` is refused in the same way. In the orphan mode the answer for a market confirms no order, so each order of the bot is asked for afterwards. One whose market could not be cancelled gets a cancel of its own.
  - The list of active orders is read by one function (`_read_active_orders`), with a `limit` of 3000. It says whether the list may be incomplete, and raises an error if the answer is no list. The search for a missing order does not rely on an incomplete list. `cancel_all` in the orphan mode and the reconciliation after a reconnect log a warning then.
  - A market buy is refused before it is sent, because the unit of its quantity is not verified. That happens before anything asks for a price, so it fails at once also if the order book is empty or missing. The argument `allow_market_buys` of the connector allows it, and is off by default. It is no field of the connector configuration: the build that runs today refuses to read a configuration with a field it does not know. A market sell works as before, and post-only orders are still rejected.

- What HB-5.4 settled for the time after a reconnect, in `nonkyc_exchange.py` and `nonkyc_api_user_stream_data_source.py`:
  - After every interruption of the user stream the balances and the active orders are asked for, once each. New orders stay blocked until both are settled and the stream is subscribed again. Only answers settle them. Before, new orders were let through after 15 seconds, whatever was known by then. Cancelling is never blocked.
  - Every reconnect starts both parts over. An answer to a request from before the last interruption settles nothing, whether the connector asked because of an earlier reconnect or the status poll did. A balance answer that came for an earlier one still updates the balances, as every poll does; a late list of orders is dropped. A balance poll that was sent after the interruption settles the balances too.
  - The balances are settled by a complete answer. One without an asset that was not zero before is incomplete and blocks new orders, as before. If such an answer comes after a complete one while the orders are not settled yet, the balances are asked for again. One that was asked for before an order was confirmed does not count either, because the balance of that asset is not taken from it.
  - A balance answer with an entry that cannot be read is not used at all, also not in a normal poll: an asset without a name, or an amount that is missing, `true` or `false`, or no finite number. Before, the entries in front of it were taken over, and `false` counted as zero.
  - The orders are settled by a list that is complete and readable, and a usable answer about each tracked order that is missing in it. That answer records the fills of the order, and its state goes to the order tracker, so an order that filled or was cancelled during the interruption ends there with its events, and new orders are allowed only after that. Before, the answer was only written to the log. An order that was sent and has no exchange ID yet is one of them; the list and the request name it by its client order ID.
  - Missing fills, a list of 3000 entries and an entry that cannot be read keep new orders blocked. An entry must have its ID, market, side, quantity and executed quantity, and a purchase its price. Its client order ID can be empty, but not missing or of another type. The amounts that the orders of others hold stay as they were then, also if the damaged list came with a subscription. They are calculated after the questions about single orders, because an entry without a client order ID can be an order of the bot whose exchange ID was not known before. A market that the connector does not know is no error.
  - "Order not found" (code 20002) keeps new orders blocked too, because it says neither what became of the order nor what it has filled. The order is kept. The status poll is asked for each time, and it ends the order by the rules of HB-5.2, or finds it.
  - The user stream is subscribed again only after these requests were sent, and new orders wait for that too: an order can end in between, and until the subscription the connector would take it for active. If the list of open orders that comes with the subscription is without an order of the bot, that order has ended in between, or it is very new. Both parts are settled once more then, also if the answer to the subscription has no such list. If it has all orders of the bot, nothing is sent, and new orders are allowed as soon as both parts are settled. The first subscription after a start is not checked.
  - As long as the stream cannot be subscribed, no new order is sent, although the REST requests work. After a minute the log has an error about that, and then one every 30 seconds at most. Both parts are asked for again after each failed connection, as before. These are at least five seconds apart.
  - A part that fails is asked for again after 2, 4, 8, 16 and then every 30 seconds; the other one is not. One attempt takes 30 seconds at most. The log has a warning for each failure, and after a minute an error with what is missing. Without a connection the stream reports an interruption every few seconds. That sends no additional requests and does not shorten the pauses. If the stream is interrupted during an attempt, the next one follows at once, but only the first time. After that it counts as a failure, with the pauses and the error.
  - While the network of the connector is stopped nothing is asked for. A start goes on with what is not settled.
- What HB-8.2 settled between the ladder, the strategy and the connector, in `range_inventory_ladder.py` and `strategy_v2_base.py`:
  - The ladder goes by the tracked state of an order, and not by `is_done`, when it looks for orders without an executor and when it adds up what its orders reserve. An open order has only ended if less than the smallest quantity step is missing.
  - `StrategyV2Base.cancel` learns how a cancellation ended. If that was without success and the order is still open, the next request of an executor goes through after two seconds, and not after 60. While a request is under way there is no second one, however long it takes. A cancellation that the connector counts as "order not found" still waits for the minute, because the connector gives an order up after four of them. Connectors with a cancellation of their own (paper trade, Injective, Dexalot, Gateway) and the classic strategies are as before.
  - While the connector says that it is settling, the ladder places nothing and keeps what it owes. A refresh that has nothing to cancel stays owed too, because its rebuild may only be waiting, and the price and the balances can be others once it can be placed. That time does not count towards the 900 seconds after which the record of a rebuild expires, and no attempt to place a missing level is made in it. The time in which the ladder has no cycle, because the connector is not ready, does not count either. The time before and after does. Cancelling and booking go on.

### Known weaknesses between the ladder, the strategy and the connector, left as they are

- An executor that was issued just before the connection was lost has its orders refused while the connector settles, and fails when its retries run out. Its level counts as placed all the same, and its amount is reserved until it ends. If the whole side is empty then, the watchdog for that rebuilds it after 60 seconds (`empty_side_watchdog_seconds`). A single level comes back with the next refresh or the watchdog for idle budget (300 seconds). That is how the ladder worked before.
- A cancellation that gets no answer at all from a connector without a time limit of its own is repeated only when the HTTP client gives the request up, which is after five minutes by its default. Time in the queue of the rate limit comes on top. Before, the next one went out after 60 seconds, also beside a request that was only waiting. NonKYC ends every request after 30 seconds at most.
- Two faults, a heal of missing levels that is waiting for its balance when the connection is lost, and a fill in that time: the heal hides the reason for the full rebuild. The rebuild comes with the next refresh or the watchdog for idle budget (300 seconds).

- What HB-8.1 settled where the connector, the recorder and the stop meet:
  - A creation can wait for the rate limit after the connector has let it through. If the user stream is interrupted during that wait, or a balance answer turns out to be incomplete, it is not sent any more. It fails as one that was never sent, and what it held is given back. Cancellations and requests that read something are sent as before.
  - The record of a stop says "not confirmed" of an order whose cancellation the exchange has accepted and that is still open, and "failed" only if no cancellation of it was accepted. `cancel_all` says so in the optional field `accepted` of `CancellationResult`. A cancellation that was accepted earlier, for example the one of the strategy, counts too, also if its answer comes only while the stop waits for the end of the orders. The stop reads `accepted_cancellations` of the connector for that; a connector without it loses nothing. In the orphan mode an answer for the market that is no refusal counts for the orders of the bot in it that the exchange certainly had before: those with a known exchange ID and those in the list of active orders. An order that arrives after the market was cancelled was not cancelled with it. As before, it gets no cancellation of its own, and neither does an order whose market was refused without an `error` in the answer.
  - The recorder no longer writes the placeholder `UNKNOWN` as an exchange order ID, and gives no connector an order by it. The ID stays empty until the next event of that order (a fill, or its end), which brings the real one or takes it from the order that the connector tracks. While an order is only active there is no such event, so its row stays without the ID until then. A row of an older build with the placeholder is completed in the same way, also by a fill that is recorded already. The event `order_submit_requested` of the NonKYC connector has no ID either then. The recorder is the same for all connectors, so this holds for those that use the same placeholder, too.
  - After a reconnect the warning about orders that nobody tracks compares by both IDs, and leaves out orders that have ended a moment ago. It looks again after the questions about single orders. If an attempt fails with an error or runs out of time before that, the warning comes with the next one.

- What HB-9.1 settled where the bot meets the API:
  - SIGTERM shuts the bot down with and without the user interface, and the process ends with code 0. Before, a bot with the user interface did not listen for it, and Docker killed it without a stop. `HummingbotApplication.listen_for_stop_signal` sets the handler. `run` calls it, and the quickstart does so before it starts the strategy. The signal shuts the trading core down once and then ends the user interface, which gives the terminal back. It waits for a stop that is under way. A second signal changes nothing, and no strategy starts any more after the first one. `exit` is as before.
  - The code is also 0 if the stop is not complete. What is missing is in the record of the stop and in the log, as before without the user interface. A strategy that cannot be loaded ends the process with code 1, unless a signal has ended its start.
  - `hummingbot_quickstart.py` ends the process three seconds after its event loop, also if a thread still runs. Python would wait for each thread that is not a daemon and for the thread pools: the thread of an MQTT command waits for an answer of the loop that never comes then, and a name lookup waits for the network. `bin/hummingbot.py` has the handler, but not this.
  - A signal before the application exists ends the process with code 0, because there is nothing to shut down. That holds from the first lines of `hummingbot_quickstart.py` on, also while it imports its modules or asks for the password. Windows has no such handler for the event loop; the log says that the bot cannot be stopped with a signal.
  - If the user interface fails while the signal shuts the bot down, for example because its terminal is gone, the shutdown goes on to its end, and the code is 0. Without a signal such an error ends the process with code 1, as before. A gateway that does not get ready at the moment of the signal does not matter either.
  - A strategy gets onto the clock only after the connectors have their saved orders. If these cannot be read or taken over, the start fails, and the clock that it has made is stopped before it runs. Before, the strategy went on trading after such a start had been reported as failed, without the orders that were open.
  - `RESUMED_FROM_SCRIPT_CONFIG` names the script config of the bot that this one goes on from. If nothing is saved under the own name for a connector, it gets what that bot has saved, and this is saved under the own name at once. The own state always comes first. The recorder hands the connector the trades and the exchange order IDs of both bots, and those of the orders that were taken over, whatever name their rows have. So a late fill is recorded once and with its order. If nothing is saved under the other name either, the log has a warning. Without the variable, or with the own name in it, everything is as before.
  - The row in `MarketState` of the bot before and its fills stay as they are. New fills have the name of the new bot. The row in `Order` of an order that was taken over keeps the name of the bot that has placed it, and its status goes on as it does after a restart.
  - An entry of `unresolved_orders` that the connector does not know stays at the next stop, and the record of the stop names it, until the database says how the order has ended (cancelled, completed or expired). The log says then that the entry goes. Its trades in the database are booked with that stop (HB-10.1). A recorded failure is not enough: the connector also gives an order up as failed that the exchange did not find for a while.
  - The owner file of the ladder's state counts as checked only when it was written. It is written with a temporary file and a rename, like the state. A failure is logged once, and every write of the state tries it again. A file that is there and cannot be read is not replaced, because it may name another owner. The warning about another owner comes once.

- What HB-10.1 settled for the books of the ladder after a crash:
  - A run that is killed leaves orders that no stop has named. When the ladder of the next run reads its state, it makes an entry in `unresolved_orders` for each order on its pair that the connector has taken over, whose row in `Order` names this ladder and an executor that does not exist in this run. The entry has the form of those that a stop writes. It is written together with the first booking pass, which lets go of the progress of the old executors, so a second crash loses nothing. The next stop books what the order has filled and the ledger does not have, on the way of HB-4.3. When and how the ladder places orders is as before.
  - An order whose creation the exchange had not answered when the run was killed has no row yet. It gets its entry at once all the same, from the names that the order itself has in the saved state of the connector. The row that it gets later has the same ones.
  - The ledger has the first trades of the order that add up to the progress of its executor. If the sum does not come out even, nobody can tell what is booked. The same holds without a progress if a later run has written the state, or if the executor was archived after a trade, and for a second order of the same executor that the connector has taken over. The entry has no `trade_ids` then, and `"is_booking_unknown": true`. The build before reads such an entry, and books nothing of it. The log names the order, the stop has the result `failed` with the order in its reason, and nothing of it is booked.
  - If the executor had placed other orders before this one, its progress need not be a sum of trades: while the bot runs, the ladder has the largest amount that one of the orders had, in base, in quote and in fees, each for itself. So all three have to come out even then, together with the trades that the database has of those orders. Even means equal: all of these numbers are exact, and a difference that is small beside the whole can be a trade. That also takes a market whose price step and amount step have no more than six decimals, and a fee of each of these trades that is a plain amount of the quote asset. A fee in another asset was converted when the ladder booked it, so it cannot be compared afterwards.
  - If the sums do not come out even, or if nothing was booked of an executor that had traded with an order before this one, the ledger can lack trades of those orders. The entry has `"can_lack_trades": true` then, and the stop has the result `failed` with the order in its reason, also if the order itself has filled nothing. In the second case what the order itself fills is booked all the same, because none of it can be in the ledger.
  - An entry whose order the connector does not know, because it has ended in a run that was killed, gets its trades from the database. The columns have six decimals. So this is done only if the price step and the amount step of the market have no more, and if the trades that the entry names add up to its `filled_base`. Otherwise the stop has the result `failed` as well. It also has that result if the trades cannot be read, with an error in the log. The entry stays in the state then, and the next stop tries it again.
  - A fee in a third asset costs what the recorder has converted it to when the trade was reported. If there was no rate then, the fee stays unavailable: the ledger gets the estimate of the ladder, and `unavailable_fees` names the executor, as with any other executor.
  - An order whose row names no controller is named in the log when the ladder reads its state, and it is not booked. Each ladder on the pair names it, because it could be of any of them.
  - `MarketsRecorder.get_origin_of_order`, `get_recorded_order` and `get_recorded_fees` only read. No table has changed.

### Known weaknesses of the NonKYC connector, left as they are

- HB-6.3, closed by the operator after its sixth fix round (45 of 46 points verified). What is left in the tools for the switch:
  - `compare_fills.py`: when `--since` lies inside a part of the journal, a missing booking can pass if an older fill of the same order that is only found by the lifetime lookup has the same fee. Choose `--since` before the start of the
    last journal part, then the whole part is added up.
  - `compare_fills.py` does not compare the exchange time of a row, and does not look for a second row of the same trade under another order. The unique index of the table prevents the second one for orders of one bot.
  - `funded_test.py`: an answer that lists the same trade twice, while the sum still fits, makes the tool sell the gross amount. Read the plan that it shows before the sale.
  - `check_ladder_state.py` knows nothing of orders that were placed by hand: the surplus that it predicts still has the amounts that those hold.

- **HB-5.2c, closed by the operator after its fourth fix round** (last review: R4-001 and R4-002; all 24 earlier points are verified). Both are about the available balance within a moment: the first answer to the balance
  subscription arrives after an order has been sent, filled and settled; or a balance row is skipped for one pending order while another is filled at a higher fee than was reserved. The available amount is then too high
  until the next balance message or poll. The exchange refuses an order that the account cannot pay (20001).
- **HB-5.1, closed by the operator after its third fix round** (last review: R2-001, R2-002, R2-006, R3-001, R3-002 and R3-003). What is left needs an answer
  of the exchange that is complete and well formed but false: a trade report with the trade ID, the exchange ID, the side or the quantity of another trade; a report that names a manual
  order's ID before the answer to the creation arrives; an answer to a creation that names another client order; a trade time below one millisecond. The
  connector has nothing to check such an answer against, and NonKYC has not been seen to send one.
- Two faults, a lost trade message and a trade row that stays unreadable: the order stays open, with the warning, and its trades are asked for in every polling cycle. It ends when the row can be read or when the operator steps in.
- Two faults, an unreadable row and an order that is no longer tracked: the row is read again for ten minutes. After that the fill is missing.
- Two faults, missing fills and an exchange that no longer knows the order: the order stays open, with the warning, until its trades are listed or the operator steps in. The reported quantity is not saved, so after a restart the order can end as failed without the fills, unless the exchange reports the quantity again.
- An order that appears on the exchange only after three misses have ended it, which is about ten minutes after its creation, is live without the bot knowing it. Nothing is known about such a delay on NonKYC.
- An order of unknown outcome stays open for good if the account always has 3000 active orders or more. The warning names the reason.
- Two faults, a creation without an answer and an exchange that goes on not finding the order by its client order ID although it has filled: a trade of the account names only the exchange ID, which nobody knows, so the fill looks like one of somebody else and the order ends as failed. HB-5.2 asked for the owner of every such trade; the brief of HB-5.2c removes that, because the exchange takes the client order ID in the request for the order.
- Two faults, a trade row that stays unreadable and an exchange that no longer finds its order: every bulk poll within the overlap of ten minutes shows the order and starts the count over. After that the order can end as failed without this fill, unless the exchange has reported its quantity.
- An order of which a part has filled and that the exchange no longer finds at all stays open for good, with the warning and with its fills recorded, until the operator steps in or the bot stops. Neither the list of active orders nor the trades can say what became of the rest. Whether NonKYC ever forgets an order that has traded is not known. A market buy that has filled is such an order too: the unit of its quantity is not verified, so nobody can say that it is complete.
- A creation that is refused with a code that is not in the list above, or without a code that can be read, counts as an unknown outcome. The order fails after about ten minutes then and not at once, and its money is held until then.
- An order of unknown outcome that never arrived stays open, with its hold and the warning, as long as the account trades have a row since its creation that does not say which order it belongs to. For an order whose exchange ID is known the row counts only for the ten minutes of the overlap.
- Two faults, a database that fails right before a creation is sent and a restart before it is answered: the new process does not know the order.
- Two faults, a refused creation and a database that fails when that is saved, and then a restart before the next save: the order is looked for like one of unknown outcome, and its money is held for up to ten minutes. The strategy gets the failure a second time then.
- If the balance message of the stream comes before the answer to the creation, the hold counts twice until the next balance message or balance poll. That was so before HB-5.2c, and nothing in the message says whether it has the hold.
- If the trades since the last watermark fill more than ten pages, a miss waits for the bulk poll to get through them. The order stays open with its hold until then.
- There is no hold for a market buy of unknown outcome, because it has no price. Only what its recorded fills have cost is taken off.
- The total of an asset, not what is available of it, can be the one from before a fill if the balance was asked for before the fill and is answered after the stream has brought the new total. The next balance corrects it. That was so before HB-5.2c.
- If the first two updates after a snapshot arrive in the wrong order, the later one is accepted as the first and the other one is dropped. The levels it names stay wrong until they change again or the next snapshot comes. Nothing in an update says that one is missing before it.
- While the API key is blocked, fills arrive only by the stream, if it is still connected, and by the one status request per minute. The rest is read by the first polls afterwards. A cancel that the exchange has accepted reports no success then until the order has had its turn.
- After an interruption new orders stay blocked for as long as the exchange gives no usable answer or the user stream is not subscribed again. An order executor whose orders are blocked uses up its retries meanwhile; since HB-8.2 the ladder starts none in that time. After the first minute the log has an error with the reason for each failed attempt.
- Two faults, an interruption and one of these: a trade row of an order that has ended meanwhile stays unreadable, or the account has 3000 active orders or more. New orders stay blocked then until that changes or the operator steps in. The error in the log names the reason.
- An interruption and an order that the exchange does not find, for example one whose creation was lost with the connection: new orders stay blocked until the status poll has found or ended it, which takes about ten minutes for a new order. If a part of the order has filled, "not found" never ends it (see below), and new orders stay blocked until the exchange finds it again or the operator steps in.
- The connector hears of an interruption that comes with an error only five seconds later, because the core class of all user streams waits first. An order can be sent in these seconds. That was so before HB-5.4, and the file does not belong to this batch.
- After a reconnect an order that is still listed as active is not asked for, also if a part of it has filled meanwhile. The status poll records that fill, within two minutes. That was so before HB-5.4.
- A stream message without `executedQuantity` cannot show that fills are missing if no earlier report or list of orders has shown it, so a cancelled order finishes. The bulk poll still records such a fill while the order is in the tracker's cache, which is 30 seconds, or if the recorder has given its ID to the connector. The answer to a cancel has no such gap any more: the order is asked for after it.
- A message that shows missing fills in the middle of a polling cycle can wait for the next one, up to two minutes.
- The first start with a state that has no watermark yet, saved by the build that runs today, asks the database once for each trade of a finished order that is in neither the last 5000 trade IDs nor the newest 2000 fills of the recorder. With a long history this first poll takes longer. Every later start has the watermark.
- With market buys refused, nothing closes a short position by a market order. A position executor that sold first and reaches its stop loss, its time limit or a take profit at the market price gets a failure that it does not repeat, and the position is held. The ladders on NonKYC place limit orders only.
- A market sell, or a market buy that is allowed, while the order book is empty or missing: `ExchangePyBase._create_order` tracks the order first and then needs a price to compare its value with the minimum. That raises, so the order is not sent, but it stays open without a failure until three misses have ended it, about ten minutes later. That was so before HB-5.3, for every connector, and the file does not belong to this batch. A market buy that is refused does not get that far.
- The configuration field `cancel_exchange_orphans` of the connector has never reached it: only the fields that are marked as part of the API key are handed to the constructor. So the orphan mode is on only for code that passes the argument. That is the safe side, and the code that hands over the fields does not belong to HB-5.3.
- A stop of the bot asks a connector to cancel only if the bot tracks open orders there. So also in the orphan mode a stop without such an order leaves orphaned orders open.
- The connector sends at most 50 creations and cancels in 10 seconds. With more than about 100 open orders, not every cancel can be sent in the 20 seconds that a stop has. The rest is reported as failed and stays in the record of the stop.
- Two faults, a cancel request without an answer and an exchange that still lists the order as active a moment later although it has got the request: the order stays open, and the next cancel or poll finds the end.
- A row with a wrong trade ID that no order has yet cannot be noticed. The fill is recorded under that ID, and if the ID belongs to a later trade of another order, that trade is set aside or skipped as already recorded. The other order then stays open, with the warning. A wrong ID of a trade from before the last 5000 is noticed only while its order is tracked, or if the row is for an order that is not.
- Two faults, a wrong exchange ID in a message that comes before the answer to the creation, and a restart: the recorder has stored the wrong ID with the order (`Order.exchange_order_id` is written once, only the placeholder `UNKNOWN` is replaced since HB-8.1) and hands it back at the start. For an order that has finished by then, a late trade is not recovered, and a trade of the order that really has that ID would be recorded for it. The file belongs to HB-4 at the moment.
- At a start, `MarketsRecorder` gives the connector the exchange IDs of the 2000 oldest orders of the configuration and not of the newest (`get_orders_for_config_and_market` sorts by creation time, upwards). A fill of a newer order that is not in the saved tracking state either looks like one of somebody else and is not recovered. An unfinished order is in that state from its creation event on. The file belongs to HB-4 at the moment.

### Known weaknesses of the position executor, left as they are

HB-3.1 found these in `hummingbot/strategy_v2/executors/position_executor/position_executor.py`. They were there before the
merge, and the brief does not name them.

- A fill that is reported after the executor has ended reaches no position. Only the order executor goes on listening. This includes a close order that is still open at a forced stop: the stop does not cancel it, and what it fills afterwards is missing from the held position.
- On a perpetual market the close order does not wait for the cancel of a confirmed take profit order, so both can fill. The position is then closed twice. The executor holds all the orders, so the record is right, but the account has the opposite position.
- On a spot market the close order waits 15 seconds for that cancel and is then placed all the same. If the exchange has not released the balance, it can reject the order.
- An entry that ends with a part of it filled is not topped up to the configured amount.
- `filled_amount_quote` is zero for a held position executor. Its position has the amounts that were traded (owner decision D4), but the executor itself does not report them.
- `cum_fees_quote` of the executor counts only the part of a fee that could be converted, and `custom_info` does not say when a part is missing. The held orders do.
- The profit of a running executor values the whole entry at the market price, also when the take profit order has sold a part of it at another price. It is right once the position is closed.
- A take profit limit order that was made smaller because the balance is short is compared with the whole amount left to close. If more than 1% is missing, it is cancelled and placed again at the same size, over and over, until the balance is there.
- A close or take profit order that was made smaller because the balance is short counts as closing the whole position if the rest is still too small for an order of its own when the executor ends (`_note_provisional_close`, `open_and_close_volume_match`). That rest is in no held position, unless the retries are used up: then it is held. The rule covers a fee that was taken from the bought amount without being reported. If such a fee is large enough to trade, the executor tries to close it, the exchange rejects that order, and the executor ends as a held position that has the fee as an amount.
- `_place_close_order_now` compares the mid price without a check when the amount is large enough to trade. When the price is not a number, it raises an error, the control loop logs it and tries again on the next tick, and no retry is counted. An amount below the minimum order size needs no price and is held at once.

### Known weaknesses of grid, DCA, TWAP, XEMM and arbitrage, left as they are

HB-3.2 found these under `hummingbot/strategy_v2/executors/`. They were there before the merge, and the brief does not
name them. HB-7.2 added the last five about XEMM and arbitrage.

- All five: a fill that is reported after the executor has ended reaches no position. An order that the exchange calls filled, but whose trades were never reported, is not ordered again, and the held position has only the amounts that are known of it.
- `grid_executor.py`, a rejected order: while the grid is running, a rejected order is placed again on the next tick and not counted as a retry. An exchange that refuses every order gets one per tick.
- `grid_executor.py`, a small rest: a level whose rest is too small for an order of its own is not used again until the grid closes.
- `grid_executor.py`, a take profit order that has sold a part of its level: that part has left the position, but its profit and its volume are in the reports of the running grid only once the round is complete or the grid has ended. Since HB-7.1 this is so while the order is live, and not only after it was cancelled.
- `grid_executor.py`, `on_start`: if the balance check stops the grid, a barrier that is already reached sets it back to SHUTTING_DOWN. It then ends with the close type of the barrier instead of INSUFFICIENT_BALANCE.
- `grid_executor.py` and `dca_executor.py`, a fee from the bought amount: the market order that closes the position is not reduced to the balance. If the exchange took its fee from the bought amount, it can reject that order. The retries run out then, and the position is held. The grid subtracts the fee if `deduct_base_fees` is set.
- `controllers/generic/grid_strike.py` and `controllers/generic/multi_grid_strike.py`: their own checks take a limit price of zero for a BUY grid and reject it for a SELL grid. The executor accepts it for both sides.
- `executor_base.py`, `_is_finished`, and with it `grid_executor.py`, `dca_executor.py` and `twap_executor.py`, two faults in one wait: the exchange calls an order filled before its trades have arrived, and the connector loses the order while its tracker still waits for them. Once the connector has dropped it, the order is settled at what is known to have filled (HB-7.1), so the missing amount is ordered once more although the exchange has filled it. Trades that arrive late are counted.
- `twap_executor.py`, a slot whose order the exchange cancels without being asked: it gets no other order, and the executor stays RUNNING until it is stopped. Since HB-7.1 that includes a large order that is cancelled some quantity steps before it is complete.
- `twap_executor.py`, `early_stop`: an executor that is stopped early without keeping its position ends as COMPLETED. It sells nothing, and what it has bought is in no held position.
- `xemm_executor.py` and `arbitrage_executor.py`, `early_stop`: it ends the executor at once. XEMM cancels only its open maker order and arbitrage cancels nothing, so an order can still fill afterwards. At a bot-level stop the orchestrator cancels the rest and holds what has filled. If a controller stops one of them while the bot runs, it does not: without `keep_position` what was traded is in no position, and with it what fills later is missing.
- `xemm_executor.py`, a hedge that the exchange cancels: `control_shutdown_process` counts it as done, so it is not placed again. The executor ends, and what the hedge has not traded stays open.
- `xemm_executor.py`, `get_net_pnl_quote`: it takes the maker leg from the taker leg for both sides. If the maker order sells, the profit before fees has the wrong sign. `test_net_pnl_short` expects that.
- `arbitrage_executor.py`, a leg that the exchange cancels: it is not placed again, so the executor stays SHUTTING_DOWN, with the other leg open, until the bot stops.
- `arbitrage_executor.py`, `get_net_pnl_pct`: it divides the profit by the amount that the last buy order bought, in the base asset.
- `xemm_executor.py`, a maker order whose creation the exchange has not confirmed by the next turn: it counts as an order without a profit, so it is cancelled and replaced. On a slow exchange this can go on and on. No second order is placed before the first one has ended.
- `xemm_executor.py`, `get_net_pnl_quote` and `get_cum_fees_quote`: if the two markets have different quote assets, they add and subtract the amounts without converting them. `arbitrage_executor.py` does the same.
- `xemm_executor.py` and `arbitrage_executor.py`, an order that the exchange calls filled and of which not a single trade arrives: the executor waits, and warns, until the bot stops. The position then has what is known.
- `xemm_executor.py` and `arbitrage_executor.py`, a trade that is reported more than 30 seconds after its order was called filled: the executor has ended by then, so the trade is only in the table `TradeFill`. If the order was for a fixed amount, what the executor knew is a held position by then, and its warning names the order. For a purchase with an amount of the quote asset (Gate.io, Bitget, BitMart, Coinbase) nothing says so.
- `xemm_executor.py` and `arbitrage_executor.py`, `filled_amount_quote`: it is zero in every record, as before, so the volume of a completed trade is in no performance report. `arbitrage_controller.py` and `xemm_multiple_levels.py` count only executors with a volume, so their limits for the imbalance, and the pause of the arbitrage controller after a trade, never act. With a volume they would: at its default limit of 1 the arbitrage controller would stop after one trade. That needs a decision of its own, and one about markets with different quote assets (CDX-P1-R2-004). The amounts are in `custom_info`.

### Known weaknesses of the orchestrator and the strategy base, left as they are

The brief names the first three. HB-3.3 found the others. They were there before the merge, and the brief does not name them.

- `executor_orchestrator.py`, a held fee: it is a JSON number, so it keeps about 16 digits.
- `order_executor.py`, a completion event: if an order is rebuilt from one and gets further fills, the quote amounts that add up are partly estimated.
- `executor_orchestrator.py`, a position without a price: its unrealized profit is shown as zero, so the total profit is provisional until the price is back.
- `executor_orchestrator.py`, configured initial positions: they replace the saved position at every start, not only at the first one, so what was traded since is forgotten as long as they are in the configuration. If the configured side is the opposite of the saved one, the old row stays. Without the configuration, a later start loads both and logs the warning about two rows.
- `executor_orchestrator.py`, configured initial positions on a perpetual market: a long and a short entry for one market stay two positions, which is right in hedge mode only. In one-way mode every fill goes to the first of them. If that one changes sides, both are on the same side at the stop, and the row of the second replaces its row. The position mode is not known yet when the entries are read. The live ladders use the NonKYC spot connector, so this does not concern them.
- `executor_orchestrator.py`, `get_all_reports`: while the report of one executor raises an error, no controller gets a new report. The strategy logs the error on every tick and keeps the last reports.
- `market_making_controller_base.py`, `compute_wallet_seed_amount`: it answers zero when the balance cannot be read. The strategy takes that for an empty wallet and does not try again, so the controller starts without its position.
- `strategy_v2_base.py`, `_seed_wallet_balances`: as long as there is no price, it logs a warning and its summary on every tick.
- `strategy_v2_base.py`, `update_controllers_configs`: a controller that is added while the bot runs gets no wallet seed and no initial positions, and it is not started.
- `strategy_v2_base.py`, `_collect_initial_positions`: with a configuration that is not a `StrategyV2ConfigBase` it logs an error, which has no effect.
- `strategy_v2_base.py`, `on_stop`: a second call raises an error at its very end if MQTT is on, because the publisher is gone. Everything is stored by then.

### Known weaknesses of the ladder's final booking, left as they are

HB-4.3 was closed by the operator after its third fix round. What its last review still names needs an order that a **previous** stop left open, which happens only when its cancellation
failed, together with something else:

- That order fills during the next stop, and the wallet was adjusted in between because of a withdrawal or a deposit (R3-001, R3-002 with more than 50 adjustments, R3-005): the ladder's owned amount can be off by
  the amount of that fill. `compare_fills.py` (HB-6.3) shows it, and the resume preview names the open order.
- The database refuses the position of that order until the stop is over (R3-004): the stored position stays behind, and the stop record does not say so. The database's own error is in the log.
- A fee in a third asset without a conversion route, with a wallet adjustment on top (R3-003): a known part of the fee can be taken twice. NonKYC charges its fees in the quote asset.

### Known weaknesses where the bot, the API and the stack meet, left as they are

From the review of both programs together (2026-12-24). The rest of its points is fixed in HB-9 and API-4.

- A bot that is deployed without a resume, with the same controller id and pair as an earlier one, takes over the position row of that one, with its profit and loss. The deployment of the ladders always resumes, or uses a new id.
- `watch_first_cycles.py` reads the whole database: if a second bot starts in the same database during the watch, it reports a restart, and it can count the failed or ownerless order of the other bot. Watch one bot at a time. With an SQLite
  file of its own for each bot, the file has to be there before the watch begins, so the first events can be missed; the owner's bots use PostgreSQL.
- The Docker policy shows the API nothing of the image and the Compose project of the containers of the stack. So `GET /system/info` can name the VPN container instead of the API, or no version. Nothing decides by it, and the policy refuses an
  upgrade of the API by itself anyway.
- HB-10.1, found by its last verification: if a fee is charged in a third asset without a known rate, the ladder has booked its estimate, and the process is killed before a stop, then neither the state nor the record of the next stop says
  that this fee was only an estimate. The trade itself is booked once. NonKYC charges its fees in the quote asset.
- Order events that a bot wants to send before it reaches the message broker for the first time are lost if that takes longer than 30 seconds. The books and the database do not depend on them.
- `hummingbot-password-init` writes its file into its own container on a new, empty share, and would copy the verifier of the bot into the profile of the API if that one had none. The owner's share has both files.
- An engine package whose commit begins with a zero and has only digits in its first nine places has another name than the API's script expects. Take the next commit then.
- `RESUMED_FROM_SCRIPT_CONFIG` finds the bot before only in the same database. With a file of its own for each script config, the recorder warns that nothing is saved under that name.
- The variable has to stay set when the bot is started again. Without it the bot still has the orders that it has taken over, but a late fill of an order that had ended before is not recognised any more.
- Two faults: a bot goes on from one that has itself gone on from another. If an order of the first one ended while the second one ran, and a trade of it was missed until then, the third one does not know the order, and the trade is not recorded.
- An entry of `unresolved_orders` whose order neither the connector nor the database can say the end of is named at every stop, for good. It does not keep the ladder from placing orders. One way to get there: a run is killed before the exchange has answered the creation of an order, the order has never arrived there, and the next run is killed as well after it has found that out.

### Known weaknesses of stopping a bot, left as they are

- HB-9.1 (CDX-P1-002): a stop can take longer than the 10 seconds after which `docker stop` kills a container by default. If an order was cancelled a moment ago and has not filled completely, the strategy waits 5 seconds for a late fill (HB-4.3) and the core
  5 seconds more (HB-4.2), and the control loops, the executors and the connections need their time too. If a cancellation is not confirmed, it can take well over a minute. Both waits are there so that no late fill is missed, and the tests of HB-4.3 rely on the second
  one, so HB-9.1 did not shorten them. Whoever stops the container has to give it more time, for example `docker stop -t 120`. That goes for the API too. If the container is killed all the same, the fills until then are in the database, but the code is 137, the run has no
  end in the database, and the last booking of the ladder can be missing.

- HB-8.1, left open after its review (all medium, they concern only the reason or the id in a record, never the orders themselves): a cancellation that the exchange acknowledged can still get the reason "failed" if its answer named an
  exchange id that was not known yet and the status request right after it failed, or if the answer came after the six seconds of confirmation. In the explicit orphan mode an unreadable answer to the cancellation of a whole pair counts
  as accepted. An `Order` row keeps an empty exchange id until the next event of that order, also when a report has named the id before.

HB-4.2 was closed by the operator after its fourth fix round. What its last review still names:

- Two commands at the same moment (P2-006, P2-V002): a start or a second stop that comes in through MQTT and is still queued when a stop ends can run after it. The owner works
  alone and sends one command at a time.
- A public stream that is already disconnecting when the connector is restarted, and whose disconnect fails, is not named in the record (P2-V003). The process ends anyway.
- An order that is cancelled before the exchange has acknowledged its creation can stay as open in the saved market state if another order's event saved that state in between (P2-R3-002).
  The next start asks the exchange for it and closes it.
- A stop that is told **not** to cancel orders (P2-R4-001): an order whose FILLED status arrived within the last five seconds, with a trade message still missing, can stay open
  in the database. The next start recovers its trades.
- A record that was written again after a failed database write (P2-R4-002, P2-R4-003) can show the time and status of the creation, or a later cumulative quantity in its lifecycle row.
  The fills themselves are right.
- Kraken can start one balance request after its shutdown (P2-R4-004). The owner trades on NonKYC.

HB-4.3 leaves these for the books of the ladder:

- A trade that is reported after the connectors are gone is not in the books of that run. If its order was still open or lost at the stop, the record of the stop and the state of the ladder name the order. The next run books the trade when it stops, from the order that the connector has taken over, or from the database if the connector no longer has the order (HB-10.1). If the order had ended before the stop, the trade is in the database only.
- A stop that goes no further after the strategy has ended, for example a refused exit, leaves the connectors open. What fills then is booked by the next stop, and not before. If the process ends without one, it is not in the books.
- What the orders of a killed run fill is booked by the next stop, and not before (HB-10.1). Until then the ladder reports an order that is still open as one without an executor and places no new one, as before.
- An order that has filled completely, or was cancelled after a part of it had filled, in the last moment before the process is killed: the connector does not hand it over, because it has ended. If the ladder had no cycle after that trade (it has one every second), the trade is in the database only. The same holds for an order of a killed run that ends in the next run before the ladder has read its state, if that run is killed as well.
- The row of an executor whose run was killed does not exist, and its position is not stored either. The stop books the fills of its orders in the ledger, and the log says at each of its steps that they are missing from the row and the position.
- Two faults: the database does not answer when the ladder reads its state after a crash. The orders are only named in the log then, and what they fill is not booked, in the runs after that neither.
- Two faults: the first run after a crash is one of the build before HB-10.1, and it writes the state. It lets go of the progress and names no order, so nobody can tell what is booked. The next run of this build only names the order, and its stop has the result `failed`.
- A run is killed after an executor had replaced an order of which a part had filled. What the ladder books of such an executor while the bot runs can be less than what its orders have filled together, and only a stop makes up for that. If the sums of the trades do not come out even after the crash, the open order is only named, the stop has the result `failed`, also if that order never fills, and what the ledger lacks of the orders before it stays missing as well. If the ladder had booked nothing of the executor, the open order is booked, but the orders before it are not, and the result is `failed` too.
- A lost order whose executor was archived after a trade, because the connector had given the order up, gets an entry at the next start as well. Its trades up to then are booked as a rule, but the state does not say so any more. Every stop has the result `failed` and names the order until the exchange says how it has ended.
- If the fund is seeded again (`reseed_fund_from_wallet_once`) while an order of an earlier run is open, the new fund has neither the money in that order nor what it buys. The state goes on naming the order, without `trade_ids`, and its fills are not booked.
- If an executor cannot be read at the stop, the result is `failed`, and what its ladder's orders fill after that is not booked, because nobody knows how much of it is in the books already.
- If the state cannot be written even at the second try, the last fills are not in the books of the next run either. The record of the stop says so. The same holds for the running total in the purse journal.
- A synchronous stop has 30 seconds. If it is interrupted while the executors stop, the last fills are booked only by a second stop.
- `unresolved_orders` names the orders of order, position, grid, DCA and TWAP executors. Those of XEMM, arbitrage and liquidity executors are only in `in_flight_orders`. The ladder has only order executors.

### Known weaknesses of the MQTT bridge, left as they are

HB-4.1 found these in `hummingbot/remote_iface/mqtt.py`. They were there before the merge, and the brief does not name them.

- `_drain_outgoing`: a message that is being sent at the moment the connection breaks is not sent again. If it is the reply to a command, the caller waits until its own time limit, although the command was carried out. Messages that are still in the queue are not affected.
- `MQTTNotifier`: the application hands its notifications to `add_message_to_queue`, but this class sends only what it gets through `add_msg_to_queue`. The others stay in a queue that nobody reads, so nothing that the application notifies, for example "Hummingbot stopped." or the text of an asynchronous status command, reaches the `/notify` topic. A repair would send messages that the readers of that topic do not get today, so it needs a decision.
- A request that cannot be parsed gets no reply, only a log line.

### Known weaknesses around a missing rate, left as they are

HB-2.1 found these while it checked every caller of the rate lookup. It did not change them.

- `hummingbot/strategy_v2/executors/lp_executor/lp_executor.py`: `_get_quote_to_global_rate` and `_get_native_to_quote_rate` answer 1 when there is no rate. The second converts the network fee, so without a rate that fee is counted in the native token as if it were the quote token. Nothing calls the first. This is upstream code that the owner does not run.
- `hummingbot/strategy/amm_arb/data_types.py`: `profit_pct` answers zero when a rate is missing, and an upstream test expects it. With a `min_profitability` of zero or less, the strategy could trade on a profit it does not know.
- `hummingbot/strategy/cross_exchange_market_making/cross_exchange_market_making.py`: `tick` checks once that both conversion rates exist before it starts to trade. A rate that becomes unavailable later raises a `TypeError` in the methods that run afterwards: an open maker order stays in place unchecked, and a maker fill is not hedged until another fill or a failed taker order starts a hedge. With a Gateway taker, `check_if_still_profitable` and `get_gateway_quotes` also use a rate without a check. A repair has to cancel the maker order and to schedule the hedge again, which changes how the strategy trades, so it needs a phase of its own.
- `RateOracle.get_value` shows a token without a rate as zero. Only the status display of the liquidity mining strategy uses it.
- `RateOracle.get_rate`, `rate_async` and, until the first prices are stored, `stored_or_live_rate` ask only the rate source and never a connector's order book. When the source has no real USD price, they value USD as USDT even if a connected exchange shows a different price. The balance, rate, history and performance displays and the metrics collector use them. The arbitrage executor uses `get_pair_rate`, which asks the order books first.

## Cleared tests

These tests have left `test/upgrade_quarantine.txt`. The rows keep the failure as it was on the staged merge.

### Cleared by the brief's HB-1.2, tests that already failed before the merge (46)

No test was retired, skipped or loosened, and none is left for the Linux image alone.

| Cause | Tests | What was changed |
|---|---|---|
| `hummingbot/core/cpp/LimitOrder.h` and `LimitOrder.cpp` declared the order creation time as `long`, which is 32 bits with Microsoft's compiler, while `LimitOrder.pxd` says `long long`. The microsecond time was cut, so every order looked decades old and was cancelled at once. | 25: `pure_market_making` (20), `avellaneda_market_making` (2), `liquidity_mining` (1), `perpetual_market_making` (1), `test_order_age` (1) | The code: `long long` in the member, the constructor and the getter. `long` is already 64 bits on Linux, so the bot is unaffected. The other time values under `hummingbot/core/cpp/` are `double`. |
| The tests used the shared event loop after an earlier test had closed it. | 18: NonKYC | The tests: each one runs on its own loop (`LocalTestEventLoopWrapperTestCase`). Every assertion is kept and no connector code changed. The two order failure tests also run the order update they queue before their loop closes. Two companion tests in `test_nonkyc_phase2_fixes.py` close gaps the review found: fills are still fetched for an order without a creation time, and an interrupted stream really closes its connection. |
| The expected log line did not list the three fields the fork added to `OrderUpdate` (`exchange_timestamp_ms`, `received_timestamp_ms`, `source_channel`), which are part of its printed text. | 1: `test_update_order_status_when_failed` (Binance) | The test: it expects the full text, as the Kraken and MEXC tests already do. |
| The config leaves `conversion_rate_mode` at its default, the rate oracle, and the test never gave the oracle an ETH-WETH price. The oracle answers `None` for an unknown pair. The strategy does not trade until it has the rates (`tick`), but the test calls the sizing methods directly. | 1: `test_price_and_size_limit_calculation_with_slippage_buffer` | The test: it puts the 1 ETH = 1 WETH rate its expected values assume into an oracle of its own. |
| The test puts a folder of stand-in tools on the script's search path and asked `cygpath` for the folder's name. In the gate `cygpath` answered `/cygdrive/c/...`, which the bash that runs the script could not open, so no tool was found and the script printed `hash-unavailable`. Why the two disagree was not established. | 1: `test_provenance_falls_back_to_md5_when_sha256sum_unavailable` | The test: it asks that same bash for the folder's name, and now also checks that the stand-in tools are found and that the script prints no error. The stack files are unchanged. |

| Test | Class | Why | First line of the failure |
|---|---|---|---|
| `test/hummingbot/connector/exchange/binance/test_binance_exchange.py::BinanceExchangeTests::test_update_order_status_when_failed` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: False is not true |
| `test/hummingbot/connector/exchange/nonkyc/test_nonkyc_phase2_connector_hardening.py::TestServerDisconnectBackoff::test_disconnect_recorded_in_on_order_failure` | pre-existing at the fork tip | Fails at the fork tip too: depends on test run order (event loop closed by an earlier test). | RuntimeError: Event loop is closed |
| `test/hummingbot/connector/exchange/nonkyc/test_nonkyc_phase2_connector_hardening.py::TestServerDisconnectBackoff::test_non_disconnect_error_does_not_set_backoff` | pre-existing at the fork tip | Fails at the fork tip too: depends on test run order (event loop closed by an earlier test). | RuntimeError: Event loop is closed |
| `test/hummingbot/connector/exchange/nonkyc/test_nonkyc_phase2_fixes.py::TestFix1TradeQueryPagination::test_since_param_included_when_order_has_creation_timestamp` | pre-existing at the fork tip | Fails at the fork tip too: depends on test run order (event loop closed by an earlier test). | RuntimeError: Event loop is closed |
| `test/hummingbot/connector/exchange/nonkyc/test_nonkyc_phase2_fixes.py::TestFix1TradeQueryPagination::test_since_param_omitted_when_no_creation_timestamp` | pre-existing at the fork tip | Fails at the fork tip too: depends on test run order (event loop closed by an earlier test). | RuntimeError: Event loop is closed |
| `test/hummingbot/connector/exchange/nonkyc/test_nonkyc_phase2_fixes.py::TestFix1TradeQueryPagination::test_trades_filtered_by_order_id` | pre-existing at the fork tip | Fails at the fork tip too: depends on test run order (event loop closed by an earlier test). | RuntimeError: Event loop is closed |
| `test/hummingbot/connector/exchange/nonkyc/test_nonkyc_phase2_fixes.py::TestFix2FeeCachingAndSinceFilter::test_cache_prevents_redundant_api_calls` | pre-existing at the fork tip | Fails at the fork tip too: depends on test run order (event loop closed by an earlier test). | RuntimeError: Event loop is closed |
| `test/hummingbot/connector/exchange/nonkyc/test_nonkyc_phase2_fixes.py::TestFix2FeeCachingAndSinceFilter::test_maker_taker_classification` | pre-existing at the fork tip | Fails at the fork tip too: depends on test run order (event loop closed by an earlier test). | RuntimeError: Event loop is closed |
| `test/hummingbot/connector/exchange/nonkyc/test_nonkyc_phase2_fixes.py::TestFix2FeeCachingAndSinceFilter::test_since_param_limits_trade_window` | pre-existing at the fork tip | Fails at the fork tip too: depends on test run order (event loop closed by an earlier test). | RuntimeError: Event loop is closed |
| `test/hummingbot/connector/exchange/nonkyc/test_nonkyc_phase2_fixes.py::TestFix3OrderBookReconnectBackoff::test_on_interruption_clears_sequence_tracking` | pre-existing at the fork tip | Fails at the fork tip too: depends on test run order (event loop closed by an earlier test). | RuntimeError: Event loop is closed |
| `test/hummingbot/connector/exchange/nonkyc/test_nonkyc_phase2_fixes.py::TestFix3OrderBookReconnectBackoff::test_on_interruption_disconnects_ws` | pre-existing at the fork tip | Fails at the fork tip too: depends on test run order (event loop closed by an earlier test). | RuntimeError: Event loop is closed |
| `test/hummingbot/connector/exchange/nonkyc/test_nonkyc_phase2_fixes.py::TestFix3OrderBookReconnectBackoff::test_on_interruption_handles_none_ws` | pre-existing at the fork tip | Fails at the fork tip too: depends on test run order (event loop closed by an earlier test). | RuntimeError: Event loop is closed |
| `test/hummingbot/connector/exchange/nonkyc/test_nonkyc_phase3_optimization.py::TestFix1TradeUpdatesSinceParam::test_filters_by_exchange_order_id` | pre-existing at the fork tip | Fails at the fork tip too: depends on test run order (event loop closed by an earlier test). | RuntimeError: Event loop is closed |
| `test/hummingbot/connector/exchange/nonkyc/test_nonkyc_phase3_optimization.py::TestFix1TradeUpdatesSinceParam::test_no_exchange_order_id_returns_empty` | pre-existing at the fork tip | Fails at the fork tip too: depends on test run order (event loop closed by an earlier test). | RuntimeError: Event loop is closed |
| `test/hummingbot/connector/exchange/nonkyc/test_nonkyc_phase3_optimization.py::TestFix1TradeUpdatesSinceParam::test_no_since_param_when_no_creation_timestamp` | pre-existing at the fork tip | Fails at the fork tip too: depends on test run order (event loop closed by an earlier test). | RuntimeError: Event loop is closed |
| `test/hummingbot/connector/exchange/nonkyc/test_nonkyc_phase3_optimization.py::TestFix1TradeUpdatesSinceParam::test_since_param_included_when_creation_timestamp_set` | pre-existing at the fork tip | Fails at the fork tip too: depends on test run order (event loop closed by an earlier test). | RuntimeError: Event loop is closed |
| `test/hummingbot/connector/exchange/nonkyc/test_nonkyc_phase3_optimization.py::TestFix2TradingFeesTTLCache::test_cache_refreshes_when_expired` | pre-existing at the fork tip | Fails at the fork tip too: depends on test run order (event loop closed by an earlier test). | RuntimeError: Event loop is closed |
| `test/hummingbot/connector/exchange/nonkyc/test_nonkyc_phase3_optimization.py::TestFix2TradingFeesTTLCache::test_cache_skips_when_fresh` | pre-existing at the fork tip | Fails at the fork tip too: depends on test run order (event loop closed by an earlier test). | RuntimeError: Event loop is closed |
| `test/hummingbot/connector/exchange/nonkyc/test_nonkyc_phase3_optimization.py::TestFix2TradingFeesTTLCache::test_empty_cache_triggers_fetch` | pre-existing at the fork tip | Fails at the fork tip too: depends on test run order (event loop closed by an earlier test). | RuntimeError: Event loop is closed |
| `test/hummingbot/strategy/avellaneda_market_making/test_avellaneda_market_making.py::AvellanedaMarketMakingUnitTests::test_existing_hanging_orders_are_included_in_budget_constraint` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | IndexError: list index out of range |
| `test/hummingbot/strategy/avellaneda_market_making/test_avellaneda_market_making.py::AvellanedaMarketMakingUnitTests::test_not_filled_order_changed_to_hanging_order_after_refresh_time` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | IndexError: list index out of range |
| `test/hummingbot/strategy/cross_exchange_market_making/test_cross_exchange_market_making.py::HedgedMarketMakingUnitTest::test_price_and_size_limit_calculation_with_slippage_buffer` | fails in upstream v2.18.0 alone | Fails in pristine upstream v2.18.0 in the same environment: upstream or environment, not the merge. | TypeError: unsupported operand type(s) for /: 'NoneType' and 'decimal.Decimal' |
| `test/hummingbot/strategy/liquidity_mining/test_liquidity_mining.py::LiquidityMiningTest::test_simulate_maker_market_trade` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: 3 != 0 |
| `test/hummingbot/strategy/perpetual_market_making/test_perpetual_market_making.py::PerpetualMarketMakingTests::test_status_text_when_no_open_positions_and_two_orders` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: '\n  [408 chars] 100 00:00:00\n         1  buy     50 50.00%  [57 chars]ons.' != '\n  [408 cha |
| `test/hummingbot/strategy/pure_market_making/test_pmm.py::PMMUnitTest::test_apply_budget_constraint_to_proposal` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: 3 != 0 |
| `test/hummingbot/strategy/pure_market_making/test_pmm.py::PMMUnitTest::test_basic_multiple_levels` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: 1 != 0 |
| `test/hummingbot/strategy/pure_market_making/test_pmm.py::PMMUnitTest::test_basic_one_level` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: 1 != 0 |
| `test/hummingbot/strategy/pure_market_making/test_pmm.py::PMMUnitTest::test_config_spread_on_the_fly_multiple_orders` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | IndexError: list index out of range |
| `test/hummingbot/strategy/pure_market_making/test_pmm.py::PMMUnitTest::test_filled_order_delay` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: 1 != 0 |
| `test/hummingbot/strategy/pure_market_making/test_pmm.py::PMMUnitTest::test_filled_order_delay_mulitiple_orders` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: 3 != 0 |
| `test/hummingbot/strategy/pure_market_making/test_pmm.py::PMMUnitTest::test_hanging_order_max_order_age` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: 1 != 0 |
| `test/hummingbot/strategy/pure_market_making/test_pmm.py::PMMUnitTest::test_hanging_orders` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: 1 != 0 |
| `test/hummingbot/strategy/pure_market_making/test_pmm.py::PMMUnitTest::test_hanging_orders_multiple_orders` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: 2 != 0 |
| `test/hummingbot/strategy/pure_market_making/test_pmm.py::PMMUnitTest::test_inventory_skew_multiple_orders` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: 5 != 0 |
| `test/hummingbot/strategy/pure_market_making/test_pmm.py::PureMarketMakingMinimumSpreadUnitTest::test_minimum_spread_param` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: 1 != 0 |
| `test/hummingbot/strategy/pure_market_making/test_pmm_ping_pong.py::PMMRefreshToleranceUnitTest::test_multiple_orders_ping_pong` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: 5 != 0 |
| `test/hummingbot/strategy/pure_market_making/test_pmm_ping_pong.py::PMMRefreshToleranceUnitTest::test_strategy_ping_pong_on_ask_fill` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: 1 != 0 |
| `test/hummingbot/strategy/pure_market_making/test_pmm_ping_pong.py::PMMRefreshToleranceUnitTest::test_strategy_ping_pong_on_bid_fill` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: 1 != 0 |
| `test/hummingbot/strategy/pure_market_making/test_pmm_refresh_tolerance.py::PMMRefreshToleranceUnitTest::test_active_orders_are_cancelled_when_mid_price_moves` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: 1 != 0 |
| `test/hummingbot/strategy/pure_market_making/test_pmm_refresh_tolerance.py::PMMRefreshToleranceUnitTest::test_active_orders_are_kept_when_within_tolerance` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: Limit[18 chars]-ETH/11dc1e43c96d3a950b3d645e14', 'HBOT-ETH', [51 chars]0304) != Limit[18 chars |
| `test/hummingbot/strategy/pure_market_making/test_pmm_refresh_tolerance.py::PMMRefreshToleranceUnitTest::test_hanging_orders_multiple_orders_with_refresh_tolerance` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: 5 != 0 |
| `test/hummingbot/strategy/pure_market_making/test_pmm_refresh_tolerance.py::PMMRefreshToleranceUnitTest::test_multiple_active_orders_are_kept_when_within_tolerance` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: Lists differ: ['sell://HBOT-ETH/7cdaef3321e0fdef593706f108', 'sell://HBOT[166 chars]3ab'] != [ |
| `test/hummingbot/strategy/pure_market_making/test_pmm_take_if_cross.py::PureMMTakeIfCrossUnitTest::test_strategy_take_if_crossed_ask_order` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: 1 != 0 |
| `test/hummingbot/strategy/pure_market_making/test_pmm_take_if_cross.py::PureMMTakeIfCrossUnitTest::test_strategy_take_if_crossed_bid_order` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: 1 != 0 |
| `test/hummingbot/strategy/utils/test_utils.py::StrategyUtilsTests::test_order_age` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: 2 != 1640003199 |
| `test/stack_files/test_stack_invariants.py::TestProvenanceBlockBehaviour::test_provenance_falls_back_to_md5_when_sha256sum_unavailable` | pre-existing at the fork tip | Fails at the fork tip too, before any upgrade change. | AssertionError: 'services/docker_service.py md5:56cbb5968b61c00e4343f48cdcc5fef3' not found in '[provenance] i |

### Cleared by the brief's HB-1.3, the fork's tests of two retired controllers (34)

The upgrade takes upstream's `pmm_mister` and `lp_rebalancer`, so the fork's tests of its own hardening of them are
retired, not repaired. Eight classes moved out of the test tree, unchanged. They hold 42 tests: the 34 below, and 8
that were never quarantined. All 42 are listed in `upgrade/retired_tests.txt`. Every other class in the four files is
still collected.

| Classes | Tests (quarantined) | From `test/hummingbot/strategy_v2/controllers/` | Kept in `patches/unapplied/` |
|---|---|---|---|
| `TestPMMisterCooldownLedger` | 7 (7) | `test_hbstratfix_p4_trade_ledger.py` | `test_hbstratfix_p4_trade_ledger_pmm_mister.py.txt` |
| `TestPMMisterGlobalTpSl`, `TestPMMisterPriceHandling` | 11 (10) | `test_csf_p8_generic_money.py` | `test_csf_p8_generic_money_pmm_mister.py.txt` |
| `TestLPRebalancerClosedAmountCapture` | 3 (3) | `test_csf_p9_generic_grid.py` | `test_csf_p9_generic_grid_lp_rebalancer.py.txt` |
| `TestLPRebalancerConfigValidation`, `TestLPRebalancerFailureBreaker`, `TestLPRebalancerStalePrice`, `TestLPRebalancerStateOnFail` | 21 (14) | `test_hbstratfix_p8_lp_arb_price.py` | `test_hbstratfix_p8_lp_arb_price_lp_rebalancer.py.txt` |

| Test | Class | Why | First line of the failure |
|---|---|---|---|
| `test/hummingbot/strategy_v2/controllers/test_csf_p8_generic_money.py::TestPMMisterGlobalTpSl::test_no_trigger_inside_barriers` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | AttributeError: 'PMMister' object has no attribute 'global_tp_sl_actions' |
| `test/hummingbot/strategy_v2/controllers/test_csf_p8_generic_money.py::TestPMMisterGlobalTpSl::test_partial_in_flight_close_emits_remainder` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | AttributeError: 'PMMister' object has no attribute 'global_tp_sl_actions' |
| `test/hummingbot/strategy_v2/controllers/test_csf_p8_generic_money.py::TestPMMisterGlobalTpSl::test_stop_loss_closes_position_and_cancels_executors` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | AssertionError: Lists differ: ['maker-1'] != [] |
| `test/hummingbot/strategy_v2/controllers/test_csf_p8_generic_money.py::TestPMMisterGlobalTpSl::test_take_profit_closes_position` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | AssertionError: 1 != 0 |
| `test/hummingbot/strategy_v2/controllers/test_csf_p8_generic_money.py::TestPMMisterPriceHandling::test_creates_stop_when_price_older_than_max_age` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | pydantic_core._pydantic_core.ValidationError: 1 validation error for PMMisterConfig |
| `test/hummingbot/strategy_v2/controllers/test_csf_p8_generic_money.py::TestPMMisterPriceHandling::test_exception_on_price_fetch_skips_cycle` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | pydantic_core._pydantic_core.ValidationError: 1 validation error for PMMisterConfig |
| `test/hummingbot/strategy_v2/controllers/test_csf_p8_generic_money.py::TestPMMisterPriceHandling::test_fresh_price_recovers_after_expiry` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | pydantic_core._pydantic_core.ValidationError: 1 validation error for PMMisterConfig |
| `test/hummingbot/strategy_v2/controllers/test_csf_p8_generic_money.py::TestPMMisterPriceHandling::test_nan_price_skips_cycle` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | pydantic_core._pydantic_core.ValidationError: 1 validation error for PMMisterConfig |
| `test/hummingbot/strategy_v2/controllers/test_csf_p8_generic_money.py::TestPMMisterPriceHandling::test_no_fabricated_ladder_when_price_never_available` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | pydantic_core._pydantic_core.ValidationError: 1 validation error for PMMisterConfig |
| `test/hummingbot/strategy_v2/controllers/test_csf_p8_generic_money.py::TestPMMisterPriceHandling::test_previous_price_reused_within_max_age` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | pydantic_core._pydantic_core.ValidationError: 1 validation error for PMMisterConfig |
| `test/hummingbot/strategy_v2/controllers/test_csf_p9_generic_grid.py::TestLPRebalancerClosedAmountCapture::test_failure_termination_clamps_replacement_size` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | pydantic_core._pydantic_core.ValidationError: 1 validation error for LPExecutorConfig |
| `test/hummingbot/strategy_v2/controllers/test_csf_p9_generic_grid.py::TestLPRebalancerClosedAmountCapture::test_rebalance_termination_still_clamps` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | pydantic_core._pydantic_core.ValidationError: 1 validation error for LPExecutorConfig |
| `test/hummingbot/strategy_v2/controllers/test_csf_p9_generic_grid.py::TestLPRebalancerClosedAmountCapture::test_zero_amount_termination_keeps_configured_size` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | pydantic_core._pydantic_core.ValidationError: 1 validation error for LPExecutorConfig |
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p4_trade_ledger.py::TestPMMisterCooldownLedger::test_analyze_by_level_id_takes_max_of_buffer_and_ledger` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | AttributeError: 'PMMister' object has no attribute '_trade_ledger' |
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p4_trade_ledger.py::TestPMMisterCooldownLedger::test_cooldown_status_display_survives_eviction` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | AttributeError: 'PMMister' object has no attribute '_trade_ledger' |
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p4_trade_ledger.py::TestPMMisterCooldownLedger::test_fills_recorded_even_when_price_unavailable` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | AttributeError: 'PMMister' object has no attribute '_trade_ledger' |
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p4_trade_ledger.py::TestPMMisterCooldownLedger::test_level_cooldown_releases_after_expiry` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | AttributeError: 'PMMister' object has no attribute '_trade_ledger' |
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p4_trade_ledger.py::TestPMMisterCooldownLedger::test_level_cooldown_survives_buffer_eviction` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | AttributeError: 'PMMister' object has no attribute '_trade_ledger' |
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p4_trade_ledger.py::TestPMMisterCooldownLedger::test_level_cooldown_survives_restart` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | AttributeError: 'PMMister' object has no attribute '_trade_ledger' |
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p4_trade_ledger.py::TestPMMisterCooldownLedger::test_update_processed_data_observes_fills` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | AttributeError: 'PMMister' object has no attribute '_trade_ledger' |
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p8_lp_arb_price.py::TestLPRebalancerConfigValidation::test_empty_pool_address_rejected` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | AssertionError: ValidationError not raised |
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p8_lp_arb_price.py::TestLPRebalancerConfigValidation::test_empty_trading_pair_rejected` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | AssertionError: ValidationError not raised |
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p8_lp_arb_price.py::TestLPRebalancerConfigValidation::test_non_positive_position_width_rejected` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | AssertionError: ValidationError not raised |
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p8_lp_arb_price.py::TestLPRebalancerFailureBreaker::test_breaker_trips_after_consecutive_failed_executors` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | pydantic_core._pydantic_core.ValidationError: 1 validation error for LPExecutorConfig |
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p8_lp_arb_price.py::TestLPRebalancerFailureBreaker::test_successful_position_resets_breaker` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | pydantic_core._pydantic_core.ValidationError: 1 validation error for LPExecutorConfig |
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p8_lp_arb_price.py::TestLPRebalancerStalePrice::test_configured_max_age_is_honored` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | pydantic_core._pydantic_core.ValidationError: 1 validation error for LPRebalancerConfig |
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p8_lp_arb_price.py::TestLPRebalancerStalePrice::test_fetch_failure_retains_price_but_does_not_refresh_timestamp` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | AttributeError: 'LPRebalancer' object has no attribute '_pool_price_fetch_failures' |
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p8_lp_arb_price.py::TestLPRebalancerStalePrice::test_non_finite_fetched_price_is_a_failure` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | AssertionError: Decimal('NaN') is not None |
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p8_lp_arb_price.py::TestLPRebalancerStalePrice::test_price_without_timestamp_skips_creation` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | AssertionError: Lists differ: [] != [CreateExecutorAction(controller_id='test-[692 chars]one)] |
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p8_lp_arb_price.py::TestLPRebalancerStalePrice::test_stale_pool_price_skips_creation` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | AssertionError: no logs of level WARNING or higher triggered on controllers.generic.lp_rebalancer.lp_rebalance |
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p8_lp_arb_price.py::TestLPRebalancerStalePrice::test_update_processed_data_stamps_fetch_time` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | AttributeError: 'LPRebalancer' object has no attribute '_pool_price_timestamp' |
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p8_lp_arb_price.py::TestLPRebalancerStateOnFail::test_failed_create_preserves_closed_amount_clamp` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | AssertionError: Decimal('10.2') != Decimal('50') |
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p8_lp_arb_price.py::TestLPRebalancerStateOnFail::test_failed_create_preserves_rebalance_side` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | AssertionError: Lists differ: [] != [CreateExecutorAction(controller_id='test-[692 chars]one)] |
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p8_lp_arb_price.py::TestLPRebalancerStateOnFail::test_intent_and_clamp_consumed_on_executor_observation` | new in the merge | Tests the fork's hardening of a retired controller, or builds a config upstream now validates more strictly. | pydantic_core._pydantic_core.ValidationError: 1 validation error for LPExecutorConfig |

### Cleared by the brief's HB-1.4, fee conversion and fill recording (1)

The test is about a rate of zero, but it relied on the lookup answering zero for a pair it does not know. The merged
lookup raises there, as the brief wants, and the recorder stores such a fee as unavailable. The test now gives the
conversion a rate source that answers zero, and its assertion is unchanged. That assertion alone would also hold if the
fee were multiplied by zero, so `test_flat_fee_with_a_zero_rate_is_not_multiplied` and
`test_flat_fee_with_a_zero_rate_leaves_the_other_fees_in_the_total` prove that the fee is skipped and nothing else is.
`test_flat_fee_without_a_conversion_rate_raises` covers the missing rate. The recorder treats a rate of zero as no rate
and stores the fee as unavailable in both cases; `test/upgrade/test_fill_recording.py` tests a missing rate, a price of
zero in the oracle, and a rate of zero from the oracle.

| Test | Class | Why | First line of the failure |
|---|---|---|---|
| `test/hummingbot/core/data_type/test_trade_fee.py::TradeUpdateTests::test_flat_fee_conversion_zero_rate_no_exception` | new in the merge | A flat fee with no conversion rate: zero (fork) against an error (merged lookup). | ValueError: Could not find the exchange rate for GBP-HBOT using the rate source gate_io rate oracle (please ve |

### Cleared by the brief's HB-2.1, rate lookup contract (4)

The four tests expected zero where the owner's decision D3 wants no value. They keep their names and now expect `None`.
The contract also decides two expectations in tests that were not quarantined:

- `test_rate_oracle.py::RateOracleTest::test_find_rate_skips_zero_prices` expected a stored zero back for the direct pair.
  It now expects `None`.
- `test/upgrade/test_fill_recording.py::TestFeeInQuote::test_a_rate_of_zero_is_unavailable` expected the oracle to answer
  zero when it inverts an infinite price. It now expects `None`; the fee is still stored as unavailable.

| Test | Class | Why | First line of the failure |
|---|---|---|---|
| `test/hummingbot/connector/exchange/nonkyc/test_nonkyc_rca_phase1.py::TestLastPriceErrorLogging::test_last_price_error_logs_repr` | new in the merge | Expects zero for a failed price lookup; owner decision D3 says no value. | AssertionError: None != Decimal('0') |
| `test/hummingbot/core/rate_oracle/test_utils.py::TestFindRate::test_find_rate_common_denom_zero` | new in the merge | Rate lookup contract (owner decision D3: no value, never zero). | AssertionError: Decimal('0') != None |
| `test/hummingbot/core/rate_oracle/test_utils.py::TestFindRate::test_find_rate_missing` | new in the merge | Rate lookup contract (owner decision D3: no value, never zero). | AssertionError: Decimal('0') != None |
| `test/hummingbot/core/rate_oracle/test_utils.py::TestFindRate::test_find_rate_reverse_zero_denominator` | new in the merge | Rate lookup contract (owner decision D3: no value, never zero). | AssertionError: Decimal('0') != None |

### Cleared by the brief's HB-2.2, OrderExecutor resolution and retries (6)

- The three `TestRetryExhaustion` tests never set the executor to RUNNING, and the merged method stops only a running one.
  Their setup now does; no assertion changed. `test_a_filled_active_order_is_carried_into_the_hold` also needed the code:
  an order the connector has closed as filled is no longer an order to wait for, so it joins the hold. Its stand-in order
  now also carries the FILLED state, because the method no longer trusts an executed amount alone.
- The three `TestShutdownWithAnIndeterminateOrder` tests described upstream's executor-level forced stop, which the
  owner's decision D2 rejects. They keep their names and now prove the owner's rule: the executor keeps the order past
  twelve polls, and `ExecutorOrchestrator.stop` waits a bounded time, stops it and records the known fills. The unused
  `MAX_SHUTDOWN_TICKS` and `_shutdown_ticks` are gone from the executor.

| Test | Class | Why | First line of the failure |
|---|---|---|---|
| `test/hummingbot/strategy_v2/executors/order_executor/test_terminal_exposure.py::TestRetryExhaustion::test_a_filled_active_order_is_carried_into_the_hold` | new in the merge | Upstream test of retry exhaustion; the staged method combines both sides' rules. | AssertionError: None != <CloseType.POSITION_HOLD: 10> |
| `test/hummingbot/strategy_v2/executors/order_executor/test_terminal_exposure.py::TestRetryExhaustion::test_exhausting_retries_after_a_partial_fill_holds_the_position` | new in the merge | Upstream test of retry exhaustion; the staged method combines both sides' rules. | AssertionError: None != <CloseType.POSITION_HOLD: 10> |
| `test/hummingbot/strategy_v2/executors/order_executor/test_terminal_exposure.py::TestRetryExhaustion::test_exhausting_retries_with_nothing_filled_is_a_plain_failure` | new in the merge | Upstream test of retry exhaustion; the staged method combines both sides' rules. | AssertionError: None != <CloseType.FAILED: 8> |
| `test/hummingbot/strategy_v2/executors/order_executor/test_terminal_exposure.py::TestShutdownWithAnIndeterminateOrder::test_forcing_still_carries_any_known_fills` | new in the merge | Upstream test of the executor-level forced stop that owner decision D2 removes. | AssertionError: None != <CloseType.POSITION_HOLD: 10> |
| `test/hummingbot/strategy_v2/executors/order_executor/test_terminal_exposure.py::TestShutdownWithAnIndeterminateOrder::test_it_force_stops_once_the_bound_is_reached` | new in the merge | Upstream test of the executor-level forced stop that owner decision D2 removes. | AssertionError: None != <CloseType.FAILED: 8> |
| `test/hummingbot/strategy_v2/executors/order_executor/test_terminal_exposure.py::TestShutdownWithAnIndeterminateOrder::test_it_waits_before_forcing` | new in the merge | Upstream test of the executor-level forced stop that owner decision D2 removes. | AssertionError: 0 != 1 |

### Cleared by the brief's HB-2.3, OrderExecutor accounting (2)

- `test_position_hold_public_filled_zero_but_custom_info_populated` pinned the fork's old rule that a held executor
  reports a volume and fees of zero. The owner's decision D4 wants the amounts actually traded. The test keeps its name
  and expects the real amounts, and its docstring says why. `test_fill_accounting.py` proves that they are still counted
  once.
- `test_limit_chaser_order_refresh` failed because of its mock. The order tracker of a connector is created in the
  constructor, so a mock made from the class has none, while every exchange connector does. The test now gives its mock a
  real tracker with the order in it; no assertion changed.

`test_filled_amount_quote` was not quarantined. The executor now adds up the quote amounts its orders report instead of
multiplying quantity and price, so the mock order of that test carries its quote amount too.

The review of HB-2.3 changed the input of four tests in that file; no assertion was loosened. The executor now
converts the fee of each fill itself, so `_make_filled_tracked_order`, which three tests use, builds a real order with one
fill instead of a mock with a fee total. `test_force_stop_with_position_hold_holds_fills` had two orders that were called
filled and partly filled but had executed nothing. Only an executed amount is held now, so both have one, and the test
also checks the amounts.

`test_store_all_positions_per_item_guard` in `test_executor_lifecycle_safety.py`, a fork-added test, expected a position
to be skipped at the stop when its price could not be read. That loses its fills, which the owner's decisions 4 and 5
rule out: a stop records every amount that filled, and a missing price is handled, not passed on. The test keeps its
name and now expects both positions with their amounts. It still proves that one position does not keep the next one
from being stored, now with a row that cannot be written.

| Test | Class | Why | First line of the failure |
|---|---|---|---|
| `test/hummingbot/strategy_v2/executors/order_executor/test_order_executor.py::TestOrderExecutor::test_limit_chaser_order_refresh` | new in the merge | Order executor accounting after the merge. | AttributeError: Mock object has no attribute '_order_tracker' |
| `test/hummingbot/strategy_v2/executors/order_executor/test_order_executor.py::TestOrderExecutor::test_position_hold_public_filled_zero_but_custom_info_populated` | new in the merge | Order executor accounting after the merge. | AssertionError: <MagicMock name='mock.average_executed_pr[66 chars]560'> != Decimal('0') |

### Cleared by the brief's HB-3.1, PositionExecutor (5)

- The two `test_hbstratfix_p6_ailivestream` tests built the zero barrier first, which is no longer possible. They keep
  their names and now test the same floors through the controller, with a volatility factor of zero.
- `test_close_immediate_for_perpetual` had a connector without a position mode. Every perpetual connector has one, and
  upstream reads it for the close order. The test also checks the one order that is placed now.
- The two `test_take_profit_limit_order_uses_...` tests had a connector whose trading rules were mocks. They now have
  numbers; no assertion changed.

Tests that were not quarantined and changed as well. None of them asserts less than before:

- `test_control_position_active_position_close_by_time_limit` expected the close order to be the second sell order. The
  first was a take profit order placed in the same tick, so two live orders could sell one position. The close order is now
  the only one, and the test checks that.
- `test_force_stop_with_position_hold_holds_entry_fill` had an entry that was called filled but had executed nothing. Only
  an executed amount is held, so it has a fill now, and the test also checks the amount.
- `test_market_close_order_no_nan_price` and `test_market_close_uses_mid_price_for_reference`: the mock order has an amount
  now, which the executor needs to tell whether the order is finished. The same goes for the mock orders in
  `test_deferred_close_fix.py`.
- `test_floor_does_not_touch_in_band_barriers` passes the factor to the floor instead of the barriers scaled by it, and
  checks the trailing stop too.
- `test_position_executor.py` and `test_tp_retry_fix.py` replace properties of the class `PositionExecutor`. They put them
  back now, because every later test in the same run had the replaced ones.

| Test | Class | Why | First line of the failure |
|---|---|---|---|
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p6_ailivestream.py::TestZeroTargetPct::test_barrier_floor_backstop_lifts_zeroed_barriers` | new in the merge | Upstream's stricter barrier validation rejects the zero barrier values the fork's floor used to lift. | pydantic_core._pydantic_core.ValidationError: 1 validation error for TrailingStop |
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p6_ailivestream.py::TestZeroTargetPct::test_floor_preserves_none_barriers` | new in the merge | Upstream's stricter barrier validation rejects the zero barrier values the fork's floor used to lift. | pydantic_core._pydantic_core.ValidationError: 1 validation error for TripleBarrierConfig |
| `test/hummingbot/strategy_v2/executors/position_executor/test_deferred_close_fix.py::TestDeferredCloseFix::test_close_immediate_for_perpetual` | new in the merge | Position executor barrier and close rules after the merge. | AttributeError: Mock object has no attribute 'position_mode' |
| `test/hummingbot/strategy_v2/executors/position_executor/test_position_executor.py::TestPositionExecutor::test_take_profit_limit_order_uses_close_action_in_hedge` | new in the merge | Position executor barrier and close rules after the merge. | TypeError: '<' not supported between instances of 'decimal.Decimal' and 'MagicMock' |
| `test/hummingbot/strategy_v2/executors/position_executor/test_position_executor.py::TestPositionExecutor::test_take_profit_limit_order_uses_open_action_in_oneway` | new in the merge | Position executor barrier and close rules after the merge. | TypeError: '<' not supported between instances of 'decimal.Decimal' and 'MagicMock' |

### Cleared by the brief's HB-3.2, grid, DCA, XEMM, arbitrage and the simulator (4)

- The two backtesting tests build the table of finished trades by hand. Upstream's summary also adds up the fees, so the
  table has the column `cum_fees_quote` now, and both tests check the total. No earlier assertion changed.
- The two arbitrage tests read the limit as `_max_retries`, because upstream moved it into `ExecutorBase`. Their
  assertions are the same.

Two tests that were not quarantined changed as well. `test_control_refresh_order` in `test_twap_executor.py` expected the
next maker order together with the request to cancel the old one, so both could fill. It now expects the next order once
the cancel is confirmed. The other one is `test_force_stop_mid_drain_holds_filled_levels` in
`test_grid_executor.py`. It replaced the levels of the grid by mocks and expected the filled open order of one level and
the close order of another. For a level with a close order, the hold left out what the level had bought and took the
close order even if it had not filled, so the position it handed over was wrong. The test now uses real levels and orders
and expects every order that executed something. Both names are kept, and the docstrings give the reasons.

New tests: `test/hummingbot/strategy_v2/executors/test_retry_limit_and_fills.py` runs the five executors on a real order
tracker, and proves that a grid limit price of zero means "no limit" for both sides.
`test_a_stopped_trade_pays_the_fee_of_both_legs_once_and_the_stop_once` checks the simulator with numbers.

| Test | Class | Why | First line of the failure |
|---|---|---|---|
| `test/hummingbot/strategy_v2/backtesting/test_backtesting_engine_base.py::TestSummarizeResults::test_all_winning_trades_profit_factor` | new in the merge | Backtesting summary field added on one side only. | KeyError: 'cum_fees_quote' |
| `test/hummingbot/strategy_v2/backtesting/test_backtesting_engine_base.py::TestSummarizeResults::test_known_metrics_path` | new in the merge | Backtesting summary field added on one side only. | KeyError: 'cum_fees_quote' |
| `test/hummingbot/strategy_v2/executors/test_xemm_arb_hardening.py::TestArbitrageRetryCeiling::test_control_loop_still_terminates_failed_past_ceiling` | new in the merge | Grid, DCA, XEMM, arbitrage or simulator behaviour after the merge. | AttributeError: 'ArbitrageExecutor' object has no attribute 'max_retries'. Did you mean: '_max_retries'? |
| `test/hummingbot/strategy_v2/executors/test_xemm_arb_hardening.py::TestArbitrageRetryCeiling::test_failure_events_stop_replacing_at_the_ceiling` | new in the merge | Grid, DCA, XEMM, arbitrage or simulator behaviour after the merge. | AttributeError: 'ArbitrageExecutor' object has no attribute 'max_retries'. Did you mean: '_max_retries'? |

### Cleared by the brief's HB-3.3, orchestrator and strategy base (3)

- `test_stop_with_raising_executor_info_still_stores`: its stand-in for an executor had no `status`. The code was wrong, not
  the stand-in: whatever an executor is asked for during a stop can raise. The stand-in says so now, with a `status` that
  raises. The assertions are the same.
- `test_loaded_position_realized_pnl_survives_restart` read `realized_pnl_offset`, which upstream's `PositionHold` does not
  need. It reads `realized_pnl_quote` now, and also proves that a second report does not count the saved profit again.
- `test_lp_volume_survives_position_hold_archival_and_reload` expected a profit without the fee. It expects the fee now, once
  in the profit and once in the fee total, before and after the reload. The docstring says why. The reload uses only the
  executors that were written, and the test checks that both have left the reports.

Tests in `test_wallet_balance_seeding.py` that were not quarantined changed as well. All names are kept:

- `test_creates_buy_position_hold` and `test_creates_sell_position_hold` expected a quote amount that is not a number. They
  expect the amount at the entry price now, and also check the net amount and the entry price.
- Every call of `add_wallet_position` passes the entry price, which is a new argument.
- `test_does_not_retry_on_exception` let the price lookup raise. That is a missing price, which is tried again now, and
  `test_retries_when_the_price_lookup_raises` proves it. The old test lets the calculation of the amount raise instead.

New tests: `test/hummingbot/strategy_v2/executors/test_seeded_and_stored_positions.py` uses a real orchestrator and a
database in memory. It covers a wallet seed that is sold in part, sold in full or reversed, a seed without a price, the
second seed, saving and reloading, the two rows of one market, what a stop saves when an executor raises, and what it saves
of XEMM and arbitrage on each of their two markets. Others are next to the tests they extend.

| Test | Class | Why | First line of the failure |
|---|---|---|---|
| `test/hummingbot/strategy_v2/executors/test_executor_lifecycle_safety.py::TestOrchestratorStopPersistence::test_stop_with_raising_executor_info_still_stores` | new in the merge | Orchestrator or strategy base behaviour after the merge. | AttributeError: '_RaisingInfoExecutor' object has no attribute 'status' |
| `test/hummingbot/strategy_v2/executors/test_executor_orchestrator.py::TestExecutorOrchestrator::test_loaded_position_realized_pnl_survives_restart` | new in the merge | Orchestrator or strategy base behaviour after the merge. | AttributeError: 'PositionHold' object has no attribute 'realized_pnl_offset'. Did you mean: 'realized_pnl_quot |
| `test/hummingbot/strategy_v2/executors/test_executor_orchestrator.py::TestExecutorOrchestrator::test_lp_volume_survives_position_hold_archival_and_reload` | new in the merge | Orchestrator or strategy base behaviour after the merge. | AssertionError: Decimal('-0.01') != Decimal('0') |

### Changed by the brief's HB-5.1, recovering fills (0 cleared)

No entry was left in the quarantine. These tests under `test/hummingbot/connector/exchange/nonkyc/` expected what the brief
changes:

- `test_nonkyc_phase9_hardening.py`: the first poll looks back six days and not three, and the second one starts at the
  watermark minus the overlap of ten minutes. `test_first_poll_includes_since_three_days_back` keeps its name
  and expects six days now.
- `test_nonkyc_phase2_fixes.py::TestFix1TradeQueryPagination::test_fills_are_still_fetched_when_no_creation_timestamp`: the
  request has a `limit` of 500.
- `test_nonkyc_exchange.py`: `is_order_fill_http_update_included_in_status_update` is true now, so the inherited tests check
  the fills of a status update, which they skipped before. The check of the request reads the signed URL, because the
  authentication moves the parameters there.
- `test_nonkyc_exchange.py::test_update_order_status_when_filled_correctly_processed_even_when_trade_fill_update_fails`: the
  inherited test wants an order without a single recorded fill to be completed. The connector has its own version, which wants
  the order to stay open until the fills are there, and then to be completed with the right amounts.
- `test_nonkyc_phase2_fixes.py` (`test_fills_are_still_fetched_when_no_creation_timestamp`, `test_trades_filtered_by_order_id`)
  and `test_nonkyc_phase3_optimization.py::TestFix1TradeUpdatesSinceParam::test_filters_by_exchange_order_id`: the imitated
  order now has an amount, a type and fills, as every real one has, because a trade is compared with what is left of its
  order. What the tests assert is unchanged.

New tests: `test_nonkyc_fill_recovery.py` runs the real connector against an imitation of `/account/trades` that pages like the
exchange. `TestRecordedFills` there also uses the real recorder, with a database in memory.

### Changed by the brief's HB-5.2c, asking the exchange about one order (0 cleared)

No entry was left in the quarantine. These tests from the fork, under `test/hummingbot/connector/exchange/nonkyc/`, expected the
search through the trades, the request to `/getorder`, the fee estimate, a cancel that needs no status answer, or a second
request and a pause after an error about the nonce. All keep their name and class, have the new expectation, and say so in a
docstring:

- `test_nonkyc_csf_p3.py`: `test_sentinel_status_poll_queries_by_client_id_and_repairs`,
  `test_sentinel_status_poll_never_hits_getorder_unknown`, `test_real_exchange_id_still_preferred`,
  `test_fills_for_sentinel_order_still_attach`, `test_unresolvable_sentinel_never_keys_the_map`.
- `test_nonkyc_phase2_fixes.py`: the four tests of `TestFix1TradeQueryPagination` and the three of
  `TestFix2FeeCachingAndSinceFilter`.
- `test_nonkyc_phase3_optimization.py`: the four tests of `TestFix1TradeUpdatesSinceParam`, `test_cache_refreshes_when_expired` and
  `test_empty_cache_triggers_fetch`.
- `test_nonkyc_phase5c.py`: the seven tests `test_update_trading_fees_…` that read an answer.
- `test_nonkyc_phase7c.py`: the four tests of `TestUpdateTradingFeesEdgeCases` and the two of `TestPlaceCancelFallback`.
- `test_nonkyc_asyncio_timeout_portability.py`: `test_place_cancel_success_path_unchanged`.
- `test_nonkyc_phase2_connector_hardening.py`: `test_disconnect_recorded_in_on_order_failure` raises the real error of a lost
  connection. Before, it was any error with the name of that one in its text.
- `test_nonkyc_timesync_classifier.py`: all ten tests, `test_nonkyc_expert_review_fixes.py`: the two of `TestTimeSyncClassifier`,
  and `test_nonkyc_phase2_connector_hardening.py`: the three of `TestNonceCooldown` and `test_no_nonce_cooldown_normally`. They
  asked the function that judged the texts, with errors that it never got. Now they send two creations through the real request
  method: each is sent once, the clock is not measured for it, and nothing waits.

In four files only the imitated connector changed, and no test expects anything else: in `test_nonkyc_csf_p3.py` and
`test_nonkyc_rca_phase1.py` it calculates the hold of an order and takes it off the balance with the real functions, and in
`test_nonkyc_asyncio_timeout_portability.py` and `test_nonkyc_expert_review_fixes.py` it has a real request gate for the login.

Tests of HB-5.1 and HB-5.2 in `test_nonkyc_fill_recovery.py` and `test_nonkyc_unknown_orders.py` that checked the search went with
it: its candidates, the requests for the owners of trades, and the pages that the requests for single orders shared. What they
checked besides is asked of the new request: which row counts for an order, that an order waits for its fills, that a trade is
recorded once, that a sign of the order starts the count over, and every case HB-5.2 was reviewed for (`TestAnUnknownCreation`,
`TestOrderNotFound`, `TestTheHoldOfAnUnknownCreation`).

New tests: `test_nonkyc_limits.py` for the pauses after 429 and 1034, and tests at the end of
`test_nonkyc_api_order_book_data_source.py` for the first update after a snapshot and for the pause after 1034. The imitated exchange answers
`/getorderwithtrades` in the form of `upgrade/NONKYC_CONTRACT.md`.

### Changed by the brief's HB-5.3, cancelling and order types (0 cleared)

No entry was left in the quarantine. These tests under `test/hummingbot/connector/exchange/nonkyc/` expected that the answer for
a whole market confirms every order in it, that such a request can be sent without the orphan mode, or that a market buy is sent
by default. All keep their name and class, and say so in a docstring:

- `test_nonkyc_phase5d.py`: `test_cancel_all_batch_cancels_per_symbol`, `test_cancel_all_detects_orphans`,
  `test_cancel_all_multiple_symbols` and `test_cancel_all_partial_failure`. The imitated exchange answers the question about each
  order now. In the last one the order whose market failed has a result too, which is false, and it is the only one that gets a
  cancel of its own.
- `test_nonkyc_phase7c.py`: `test_market_order_excludes_price` allows market buys, and `test_cancel_all_for_symbol_detects_error_in_200`
  and `test_cancel_all_for_symbol_success` turn the orphan mode on. So does `test_cancel_all_timeout_marks_all_as_failed`, which
  never got to the requests for whole markets without it. It checks now that they are sent and hang.
- `test_nonkyc_expert_review_fixes.py`: the three tests of `TestCancelAllOrdersFanOut` turn the orphan mode on. So does
  `test_7a_cancel_all_orders_on_exchange_wraps_dict` in `test_nonkyc_live_api.py`, which the gate does not run.
- `test_nonkyc_unknown_orders.py`: `test_a_market_buy_holds_what_its_fills_have_cost`, a test of HB-5.2c, allows market buys.

New tests: `test_nonkyc_cancelling.py`. `TestTheStopOfTheBot` there stops the bot with the real `TradingCore`, the real connector and
the real recorder, and only the exchange is imitated.

### Changed by the brief's HB-5.4, after a reconnect (0 cleared)

No entry was left in the quarantine. These tests under `test/hummingbot/connector/exchange/nonkyc/` expected that time alone lets
new orders through, or that a failed list of orders counts as settled:

- `test_nonkyc_bugfixes.py::TestFixDBalanceSettling::test_balance_settling_timeout_allows_order`, a test from the fork, keeps its
  name and class. It uses the real connector now and expects that no time opens it, and says so in a docstring.
- `test_nonkyc_cancelling.py::TestTheListOfActiveOrders::test_an_answer_that_is_no_list`, a test of HB-5.3, expects that the
  orders are not settled.

New tests: `test_nonkyc_reconnect.py`, with the real connector and its real data source of the user stream. In
`test_nonkyc_cancelling.py`, `test_a_stop_while_it_is_not_known_what_an_interruption_has_missed` stops the bot in that state.

### Changed by the brief's HB-6.2, the scripts of the owner and the stack files

None of these tests was quarantined. HB-6.2 retired the gateway, split the build script, and moved the copy of the
controllers into `sync_controllers.sh`. All fork-added tests keep their names and classes. All of them are in
`test/stack_files/test_stack_invariants.py`. The docstring of each changed test says why, together with the docstring
of its class.

| Class | Tests | What they expect now |
|---|---|---|
| `TestGatewayTransportContract` | `test_vpn_gateway_url_host_matches_a_cert_san` | The gateway is retired. The host never resolves and is no name of a gateway certificate. |
| `TestGatewayNetworkContract` | `test_vpn_gateway_shares_the_vpn_namespace_and_joins_no_network` | No service `gateway`; the API shares the network of gluetun; the file declares no network. |
| `TestGatewayHealthcheckIsNotTcpOnly` | `test_probe_speaks_https_and_no_other_transport`, `test_probe_presents_client_credentials_and_verifies_server` | No health check depends on the gateway, and no service gets its passphrase or certificates. |
| `TestGatewayProbeBehaviour` | `test_probe_succeeds_against_authenticated_mtls_gateway`, `test_probe_fails_against_untrusted_server_certificate`, `test_probe_fails_against_plaintext_gateway`, `test_probe_fails_on_non_2xx_response`, `test_probe_fails_when_nothing_listens` | The probe is gone with its service. Nothing waits for a gateway, runs its image, has a plain address of one, prepares one, or opens its port. |
| `TestControllersDestinationIsExplicit` | `test_controllers_dest_has_no_default_value`, `test_no_defaulted_destination_anywhere_in_either_script`, `test_help_text_does_not_advertise_a_default`, `test_controllers_dest_flag_parsing_still_works`, `test_validation_precedes_the_purge_and_every_docker_build`, `test_sync_cannot_silently_skip_a_missing_source_or_destination` | The option is `--dest` of `sync_controllers.sh`. It is checked before anything else. An environment variable no longer sets it. There is no purge and no opt-out. |
| `TestControllersProvenanceRecorded` | `test_manifest_is_written_into_the_destination`, `test_both_provenance_labels_are_on_the_final_docker_build`, `test_manifest_is_computed_before_the_build_that_labels_it`, `test_api_script_fetches_controllers_once_before_the_build`, `test_bot_main_wires_the_sync_call_verbatim_after_the_build` | The labels are read from the recorded `docker build`. The API script is retired and fetches nothing. The build copies no controllers and says so. |
| `TestControllersDestValidationBehaviour` | `test_unset_destination_fails_the_build`, `test_failure_message_names_the_flag_and_both_known_trees`, `test_nonexistent_destination_fails_the_build`, `test_destination_that_is_a_file_fails_the_build`, `test_existing_directory_is_accepted`, `test_no_controllers_sync_still_skips_without_a_destination` | The same rules, proved by running the whole copy script. `--no-controllers-sync` is gone and names the copy script. |
| `TestControllersManifestBehaviour` | `test_manifest_matches_the_spec_format_exactly`, `test_manifest_covers_exactly_the_synced_set`, `test_manifest_hash_changes_when_a_controller_changes`, `test_manifest_hash_is_stable_across_runs_and_paths`, `test_empty_controllers_tree_fails_rather_than_labelling_a_lie` | The same results. The functions are in one script instead of two. New is that they stop at a file or a folder that cannot be read. |
| `TestControllersSyncWritesManifest` | `test_vanished_destination_fails_the_sync_instead_of_being_recreated`, `test_opt_out_copies_nothing_even_with_a_real_source_present`, `test_sync_writes_a_manifest_matching_the_files_it_copied`, `test_manifest_is_written_even_when_no_controller_changed`, `test_replaced_manifest_is_backed_up_like_any_other_file` | The same rules in the copy script. `--check` takes the place of the opt-out: it copies nothing and reports the difference. |
| `TestApiOverlayDependencies` | `test_fork_replacement_preserves_base_dependencies_and_checks_compatibility`, `test_incompatible_dependencies_fail_the_generated_build_step` | The API image is no longer built here. The engine package is made with `--no-deps`, and a failed step leaves no package. The API repository checks the dependencies. |

`TestGatewayProbeRerunRule` (4 tests) is removed. It is not in `upgrade/fork_added_tests.txt`. It tested a helper of
this test file, which ran the gateway probe again after a crash of Node on Windows. The probe and that helper no longer
exist, so nothing is left that these tests could check.

New tests: `test/stack_files/test_owner_scripts.py` runs the three scripts whole, with the stand-ins for `docker` and
`git` in `stand_ins.py`. The classes `TestVpnNetworkRule`, `TestLoginBypassIsOff`, `TestImages`, `TestPorts`,
`TestRetiredServices` and `TestEnvironmentExample` in `test_stack_invariants.py` hold the rules for the stack files.

What no test here can prove: that a real Docker builds the image. The stand-in only shows what the scripts ask for.

### Added by the brief's HB-6.3, the tools for the maintenance window

No existing test was changed. `test/hummingbot/connector/exchange/nonkyc/conftest.py` now marks all four legacy modules
that reach the exchange as `live_api`. Before, only `test_nonkyc_live_api.py` was marked there. The three smoke modules
already have the marker in their own code, so the gate counts the same tests as before.

New tests: `test/stack_files/test_owner_tools.py` runs the Python tools of `scripts/owner` against the stand-in for the
exchange in `stand_in_exchange.py` and against files. What `check_ladder_state.py` says about the wallet, and how
`watch_first_cycles.py` reads a report, is also compared with a real ladder. The events of failed and of created orders
and the message that the bot is connected, which `watch_first_cycles.py` reads, are made by the bot's own code. Five new
tests in `TestBuild` and `TestEnginePackage` in `test_owner_scripts.py` belong to the three points that HB-6.2 had left
open.

What no test here can prove: that the real exchange, the real message broker and the PostgreSQL of the NAS answer like the
stand-ins. `watch_first_cycles.py` only passes for a run of the bot that began after its line "listening, the bot can be
started now", so in the window it is started before the bot. It also needs at least one event of an order of that run, so
it is a "fail" as long as no ladder has a reason to place one.

### Changed by the brief's HB-6.4, tests that stand alone and the new package versions

None of these tests was quarantined. Some failed when only a few files were run, because they relied on what an earlier
test had left. Only their set-up changed: every name, class and assertion is the same, and so is the program.

| File below `test/hummingbot/` | What was changed |
|---|---|
| `connector/exchange/mexc/test_mexc_auth.py`, `connector/exchange/nonkyc/test_nonkyc_auth.py`, `connector/exchange/nonkyc/test_nonkyc_phase7a.py`, `core/api_throttler/test_async_throttler.py`, `strategy/liquidity_mining/test_liquidity_mining.py` | Each test has an event loop of its own (`LocalTestEventLoopWrapperTestCase`). |
| `connector/exchange/nonkyc/test_nonkyc_phase6.py` | The same. The price list that is kept for 30 seconds is also emptied before and after each test. |
| `strategy/avellaneda_market_making/test_avellaneda_market_making.py` | Each test has an event loop of its own. The trading window of `test_calculate_reservation_price_and_optimal_spread_timeframe_constrained` ends at midnight, because the strategy refuses one that goes past it. The strategy also uses that window now: before, it still ran without one, so the test could not notice a wrong calculation. The old assertions hold at the start of the window, and new ones check the prices when half of the time is left. |
| `persistence/test_pg_integration.py` | All model classes are loaded before the tables are created. The gate has no PostgreSQL and skips these tests. |
| `connector/exchange/lighter/test_lighter_exchange.py`, `connector/derivative/lighter_perpetual/test_lighter_perpetual_derivative.py` | The connector is created without the package lighter-sdk, which is optional now. |

`test/conftest.py` is new. It adapts aioresponses to aiohttp 3.14 and does nothing with an older aiohttp.

New tests: `client/test_lighter_is_optional.py`, `model/test_sql_connection_manager.py` and
`test_a_long_answer_is_read_whole` in `core/web_assistant/connections/test_rest_connection.py`, all below
`test/hummingbot/`; the version limits in `test/stack_files/test_dependency_limits.py`, because the gate runs that folder
and only collects `test/upgrade`; one of the Dockerfile in `test/stack_files/test_owner_scripts.py`.

### Changed by the brief's HB-8.1, where the connector, the recorder and the stop meet (0 cleared)

- `test_nonkyc_cancelling.py::TestTheStopOfTheBot::test_an_order_that_stays_open`, a test of HB-5.3, expects the reason
  "not confirmed" for a cancellation that the exchange has accepted. It had the reason "failed", which was the fault.

The helper `cancel_all` of that file compares the order and the success of each result by name, because a result has one
more field. New tests are in the same file, in `test_nonkyc_limits.py`, `test_nonkyc_reconnect.py` and
`test_nonkyc_unknown_orders.py`, in `test/hummingbot/connector/test_markets_recorder_exchange_order_id.py`, and one case in
`test/hummingbot/core/test_trading_core_stop.py`.

### Changed by the brief's HB-9.1, where the bot meets the API (0 cleared)

- `strategy_v2/controllers/test_range_inventory_ladder_final_booking.py`: an entry of `unresolved_orders` that the
  connector does not know stays. `test_its_partial_fill_is_booked_and_the_next_start_names_it` expected that the next stop
  drops it, which was the fault. `test_the_next_stop_keeps_it_as_long_as_the_connector_follows_it` lets the order end in the
  connector now, instead of leaving it out of the connector.
- `client/test_headless_stop.py`: its three tests keep their names and what they check. They use the real application and
  the real core now, and the one for a bot without signals runs with the user interface too.

New tests are in both files, in `connector/exchange/nonkyc/test_nonkyc_resume.py`, in
`strategy_v2/controllers/test_range_inventory_ladder_phase9.py` and in `core/test_trading_core.py`, all below
`test/hummingbot/`.

### Changed by the brief's HB-10.1, the books of the ladder after a crash (0 cleared)

- `connector/exchange/nonkyc/test_nonkyc_resume.py`: the helpers of `TestAnOrderOfTheLadder` are in the base class
  `_LadderTestCase` now. They can start more than one ladder, and place orders of another side, price and size. Its test
  keeps its name and what it checks.

New tests are in `connector/exchange/nonkyc/test_nonkyc_ladder_after_a_crash.py`, below `test/hummingbot/` too.

### Changed by HB-7.3, stopping, storing and reporting executors on two markets (0 cleared)

- `strategy_v2/executors/lp_executor/test_filled_amount_is_volume.py`: its helper `a_report_over` makes an orchestrator
  without the constructor, so it sets the new attributes for amounts in another quote asset as well. No test changed.
- `strategy_v2/executors/test_executor_lifecycle_safety.py`: in
  `test_an_executor_of_any_type_that_cannot_be_written_is_tried_again`, the mocks of XEMM and arbitrage get two markets and
  empty lists of orders, because their row is made from these now. What the test checks is unchanged.

New tests are in `strategy_v2/executors/order_executor/test_cancel_retry.py` (the cancellations) and in
`TestABotLevelStopOfOtherExecutors` in `strategy_v2/executors/test_seeded_and_stored_positions.py` (everything else), below
`test/hummingbot/`. What they settle:

- `StrategyV2Base.cancel` keeps its notes by connector and order ID. The order tracker of the strategy knows only the ID, so
  its note about the order of the other exchange is put aside while it is asked, and given back afterwards. If one of the two
  orders ends, the order tracker drops the note whichever it is about, so the strategy has a copy of each for the same minute.
- A held XEMM or arbitrage executor reports and stores the volume and the fees that its positions have. The orchestrator does
  that in `report_of`, because the executors themselves belong to another batch. The last report that a controller gets when
  the bot stops comes from there too, so it is the same as the row.
- The totals of a controller are in the quote asset of the first market in its configuration. If that names none, it is the
  first quote asset that is counted. What was traded in another one is converted at the rate of the report. Without a rate it
  is left out, a warning says that the totals are incomplete, and the record of the executor has `None` for such a total in
  `custom_info`. That is the way of a fee without a rate, because the fields of a report must be numbers.
- Only the totals of a controller that has or had an XEMM or arbitrage executor, or that has positions in several quote assets, are converted. For every other one the amounts
  are added as they are, without a rate, as before. The first market in the configuration of `hedge_asset`, for example, is
  not the one in which it trades.
- The profit and the fees of a finished XEMM or arbitrage trade with two quote assets are converted in the same place. The
  profit is what the exchanges report for the sale, less what they report for the purchase and the fees, whichever of the two
  the maker order was. Whether the trade has finished is read from its orders, and not from the profit that the executor
  itself reports, which can be zero by chance. A fee keeps the rate of its fill.

Known weaknesses, left as they are:

- A fill that is reported after XEMM or arbitrage has ended, while a stop still waits for other executors, reaches its position,
  but its fee is converted when the orchestrator holds it. The executor no longer listens then.
- A trade that is stored while there is no rate between its two quote assets stays without a profit and without the fees of its
  second market, also if there is a rate later. Its row has `None` for them in `custom_info`, and a warning says every 30
  seconds, also after a restart, that the totals of the controller are incomplete. The same holds for one that a controller has
  stopped halfway without holding it.
- If the row of a held XEMM or arbitrage executor cannot be written at a stop, but its positions are, the next start does not know
  that the controller trades on two markets. Its totals are added as they are until it creates its first executor.
- The order tracker of the strategy also drops its note if the other order with the same ID ends before a cancellation of it was
  asked for. The next request for the first order then goes out before the minute is over, as before.
- A row that an earlier build stored for a finished trade with two quote assets keeps its mixed profit. It cannot be told apart.
- The line GLOBAL TOTAL of the status adds the totals of all controllers as they are, also if their quote assets differ.
- The last report that a controller gets at a stop is made anew, at the rate of that moment. If the rate between two quote assets has changed since the row was written, the two differ by that. The row and the positions are what counts.

### Changed by the brief's HB-7.1, the shared rules, grid and TWAP (0 cleared)

No existing test changed. New tests are in `test/hummingbot/strategy_v2/executors/test_retry_limit_and_fills.py`, for all five
executors apart from XEMM: an order that the connector has dropped while an answer that calls it filled was under way, an
order that ended some quantity steps before it was complete, the rest of a grid level whose round is not stored yet, fees in
the base asset order by order, and what TWAP reserves for the orders it has submitted. One more is for a new finding: the
fees of a whole grid level were compared with the little that was left of it, which could reach the stop loss alone.

The review of the phase has added these: a nearly filled order that the connector loses, which its tracker reports as
completed; an order of TWAP or DCA that fails with a rest below the quantity step; what a live order of the grid has filled,
which is in its position now; a grid entry that was rounded down to nothing; and the fee in the base asset that
`deduct_base_fees` subtracts. That one is subtracted only if the option is set, and only for a grid that buys on a spot
market: a perpetual market takes its fee from the collateral, also one in the base asset, so every contract is closed. It also
counts as a percentage without an asset that a spot purchase has deducted from its returns. It can show that a round has closed
too much, and it does not make the reported volume smaller, neither at the end nor while the grid runs.

The position of a grid, and with it the stop loss and the trailing stop, now has the price at which its open orders have
filled. Before, it had the price of the order, which differs if the exchange has filled it at a better one. A part whose fill has
not been reported yet still has the price of the order. Only what is left of each level counts in that price and in the fees that
the barriers see, and what the exchange has kept of a fill is a fee at the price of that fill. A round that has closed too much is
in the profit and in the volume at the price of its own open order. The barriers leave it out: they judge what is still to be
closed.

A take profit order can turn out to be for more than its level has: a fee that was taken from the bought amount, or a fill of
an earlier take profit order, is reported after it was placed. The grid cancels it then, and places one for what is left once it
has ended. If nothing is left, the round is complete and the level is used again. What was closed too much never makes the
reported volume smaller, also before the round is complete and while the market order closes the grid.

Known weaknesses of the grid, left as they are. Both are only in the reports while a grid is being closed at the market. The end is
right: it looks at what was really opened and closed, and holds a difference.

- If a late fill of an earlier take profit order completes the last level while the market order has closed a part already, the
  position shows zero although a little too much was closed.
- While the market order closes the rest of a stored round, the reported volume can be lower than before for a moment.

### Changed by the brief's HB-7.2, XEMM and arbitrage (0 cleared)

- `strategy_v2/executors/xemm_executor/test_xemm_executor.py`:
  `test_control_task_running_order_placed_refresh_condition_min_profitability` and
  `test_control_task_running_order_placed_refresh_condition_max_profitability` expected that XEMM forgets a maker order as
  soon as it asks to cancel it, which was the fault. They expect now that the order is kept, that its cancel was asked for
  once, and that no other order was placed. Their names and what they set up are as before.
- The same file: `test_get_custom_info` expected a price and a cost of 1 and a loss of 100 % before any price was read. It
  expects None for each of them now. `test_get_quote_asset_conversion_rate_none` and
  `test_get_quote_asset_conversion_rate_exception` patched an attribute of the class that the executor never reads. They
  give the executor its own oracle now, and check that it was asked and which error comes back.
- `test_net_pnl_long` and `test_net_pnl_short` of the same file, and `test_net_pnl_quote` in
  `strategy_v2/executors/arbitrage_executor/test_arbitrage_executor.py`: the orders were mocks with a fee of 1. They are
  real orders with a fill that has cost 1 USDT now, because the fee is read from the fills. The expected numbers are as
  before, but for `test_net_pnl_short`: it sells for 100, buys for 200, and expected a profit of 98. That is a loss of 102.
  XEMM had the wrong sign in every report of a trade whose maker order sells.

New tests are in `strategy_v2/executors/xemm_executor/test_xemm_costs_and_cancels.py` and
`strategy_v2/executors/arbitrage_executor/test_arbitrage_confirmed_fills.py`, below `test/hummingbot/` too.


### Changed after the three reviews of the merged HB-7 (0 cleared)

`test_net_pnl_short` is named above. New tests are in the four files of HB-7.1 to HB-7.3. What they settle:

- A stop that reaches XEMM or arbitrage after its end changes nothing, as with the other executors. The manual kill switch stops every executor that the controller still has, also the ones that have ended a short time ago.
- XEMM and arbitrage place no order if they are stopped, or the bot stops, while they ask for prices and fees.
- The hedge of XEMM names no price, so each connector takes the one of the moment. Coinbase makes the amount to spend out of a price, and sent NaN without one. Now it asks the order book, as Gate.io does, and refuses the order if that has no price.
- Foxbit named the quantity of a trade as its quote amount in the two places that ask for trades. It is the quantity times the price.
- With `deduct_base_fees`, a grid that ends as a held position hands over what the exchange has not kept, for all that was paid. The fee that was kept is in the price of the position and no longer in its fees. A sale whose fee was taken in the base asset has taken that much more from the position.
- A slice of a TWAP maker order is sized at the price of its order, and not at the mid price. If what is left of the total amount cannot be placed and no order is open, the plan has ended, also with an empty slot. A purchase cannot have a `limit_order_buffer` of 1 or more, because its price would not be above zero.
- The fee of an earlier maker order of XEMM stays in the report if the two markets have different quote assets.
- If a controller has several pairs on one connector, the first one in its configuration names the asset of its totals. Only fields with "pair" in their name are asked for it.
- The profit of XEMM and arbitrage is made of the quote amounts that the exchange reports, also with one quote asset.

Known weaknesses that the last of three reviews has named, left as they are (2026-12-25). None concerns a ladder or an order
executor on NonKYC. **Before XEMM, or a market purchase on Coinbase, is used with real money, the first three have to be closed.**

- XEMM's hedge is a market order without a price, as in Hummingbot itself, so each connector finds one in its own way:
  - Coinbase and Gate.io spend the amount at the last price level that the order reaches, and not at the average. If the order
    takes several levels, they buy a little too much, and XEMM does not say so, because it cannot check such a leg.
  - `ExchangePyBase` checks the smallest order value of a purchase at the bid, and not at the ask. If the value is between the
    two, every attempt is refused, and the trade stays without a hedge. If the bid side of the order book is empty, the order
    can stay tracked without ever having been sent.
  - Lighter allows 5% from the middle of the order book. With a wider spread the exchange refuses the hedge.
- Coinbase: if the status is asked for while the request for a new order is still under way, the connector calls the order failed.
  The executor then places it again, and both can fill. Before, a market purchase without a price could not be sent at all.
- Foxbit: a trade without a price in the answer ends that request, and the trades after it are read with the next one.
- A grid with `deduct_base_fees` that is held: a fee in a wrapped asset (WBTC) that trades above the asset itself (BTC) leaves a very
  small rebate that was not paid.
- A TWAP plan whose whole amount is spent waits for a price before it ends. With one side of the order book empty, that takes until
  the side is back.

## HB-7, after the switch: closed

The findings of the last reviews of HB-3 in the grid, DCA, TWAP, XEMM and arbitrage executors are fixed (HB-7.1 to HB-7.4,
2026-12-25). What is left is under the known weaknesses. The owner has never run these executors, so the first use of each is a
test: one executor, a small amount, on a pair with a narrow spread, and a look at the exchange after it.

## Full list

Empty: no test is quarantined.

