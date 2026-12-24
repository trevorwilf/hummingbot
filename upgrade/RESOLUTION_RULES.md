# Resolution rules for the merge with upstream v2.18.0

This branch (`upgrade/hb218`) merges upstream Hummingbot v2.18.0 (`3351adad0`) into the fork's `nonkyc`
branch (`565c64b22`, based on v2.13.0 `574e316b1`). Git merged 409 of the 439 fork-changed files without help.
The 30 files below had conflicts and were resolved by hand at staging, by the rules of the upgrade plan and the
owner's decisions. Every resolution here is **provisional**: the phase named in the last column audits it
against both parents, with tests, under review. Nothing is built or deployed from the staging commit.

"Fork" is the `nonkyc` side, "upstream" is v2.18.0. Hunks are numbered in file order as Git reported them with
the `zdiff3` conflict style.

Owner decisions referred to below:

- **D2**: an order whose state cannot be determined is kept and tracked during normal trading; only a
  bot-level stop waits a bounded time, then stops and records every amount that filled.
- **D3**: a price or rate lookup that finds no usable route returns no value (`None`), never zero.
- **D4**: a held position reports the amounts actually traded as its volume and fees.
- Retired controllers: `pmm_mister` and `lp_rebalancer` are never run by the owner; upstream's versions are
  taken whole and the fork's hardening for them is kept as an unapplied patch under `patches/unapplied/`.

## Build and configuration (audited in HB-1.1)

| File | Hunks | Resolution |
|---|---|---|
| `.gitignore` | 2 | Both hunks: fork entries, then upstream entries. |
| `Makefile` | 1 | Fork side. The fork's `test` target selects by marker; upstream's only change in the hunk (dropping the `remote_iface` ignore) is already true of the fork side. |
| `pyproject.toml` | 1 | Fork's three pytest markers, plus upstream's `timeout = 120`. Upstream's `timeout_method = "signal"` is left out: it needs SIGALRM, which Windows lacks. |
| `setup/environment.yml` | 1 | Upstream's pip list (injective 1.14, decibel, aptos, solders, lighter) with the fork's comment and a single `aiomqtt>=2.0.0` line. HB-6.4 raised the limits of six packages with known weaknesses and made lighter-sdk an optional extra in `setup.py`; `test/stack_files/test_dependency_limits.py` pins both. **Open:** pip cannot install that extra, because lighter-sdk 1.1.2 requires a urllib3 below 2.1.0 and the limit here is 2.8.0. Whoever wants to use Lighter needs another version of lighter-sdk. |

## Retired controllers (audited in HB-1.2)

| File | Hunks | Resolution |
|---|---|---|
| `controllers/generic/pmm_mister.py` | 13 | Upstream's file, whole (`git restore --source v2.18.0`). |
| `controllers/generic/lp_rebalancer/lp_rebalancer.py` | 6 | Upstream's folder, whole. |

The fork's changes to both since v2.13.0 are in `patches/unapplied/`; each patch applies cleanly to pristine
v2.13.0 (checked with `git apply --check`).

## Connectors, fees and recording (audited in HB-1.1 and HB-1.3)

| File | Hunks | Resolution |
|---|---|---|
| `hummingbot/connector/exchange/kraken/kraken_exchange.py` | 1 | Fork side: the fork's comment kept above the `float(order_fill["time"])` cast both sides have. |
| `hummingbot/connector/markets_recorder.py` | 1 | Fork side of the hunk (the fork's `TradeFill` fields). Outside the hunk, the stale `exchange=market` keyword was removed from the fee conversion call, because upstream removed that parameter from `fee_amount_in_token`. |
| `hummingbot/core/data_type/trade_fee.py` | 1 | Fork logic (a zero conversion rate adds nothing) on upstream's two-argument `_get_exchange_rate(pair, rate_source)`. Upstream removed the `exchange` parameter from `_get_exchange_rate` and `fee_amount_in_token`; no remaining caller passes it. |

## Rate lookup (audited in HB-1.3 and HB-2.1; owner decision D3)

| File | Hunks | Resolution |
|---|---|---|
| `hummingbot/core/rate_oracle/rate_oracle.py` | 3 | Union: both sides' imports and source entries, one entry per source. |
| `hummingbot/core/rate_oracle/utils.py` | 2 | Upstream side in both hunks: a zero denominator is skipped and `find_rate` falls through to `None`. The fork returned `Decimal("0")`. Outside the hunks, the docstring and return annotation were updated to say `None`. Fork callers that compare a rate with zero are audited in HB-2.1. |
| `hummingbot/data_feed/market_data_provider.py` | 1 | Upstream's contract (`None` for a failed or non-positive last traded price) with the fork's log line (connector name, `repr` of the error, traceback). |

## Message format (audited in HB-1.1 and HB-4.1)

Both sides replaced the external MQTT library with the same local code; the fork's wording and its two
strict-JSON guarantees are kept.

| File | Hunks | Resolution |
|---|---|---|
| `hummingbot/remote_iface/mqtt.py` | 4 | Fork side in all four (non-finite numbers become `null`, enum keys become names; comments). |
| `hummingbot/remote_iface/messages.py` | 1 | Fork side (docstrings only differ). |
| `hummingbot/client/command/mqtt_command.py` | 1 | Fork side (comment above the guard both sides have). |
| `test/hummingbot/remote_iface/test_mqtt.py` | 2 | Fork side: fixtures set `trading_core.strategy`, which the merged `mqtt.py` reads. |
| `test/mock/mock_mqtt_server.py` | 2 | Fork side (docstrings only differ). |

### Audit of HB-4.1

Like the audits below, this one had no access to the Git history. It read the five files of the table as one contract.
The code is in `hummingbot/remote_iface/mqtt.py`, unless another file is named.

| Part of the contract | Staged files | Verdict |
|---|---|---|
| Strict JSON | Every payload goes through `mqtt_serialize`: a number that is not finite becomes `null`, an enum key becomes its name. | Right, but the forwarder of the market events made a `float` of every `Decimal` before that, which raises an error for a signaling NaN, so the event was lost. Changed in HB-4.1: it uses the same rule. The fake broker read with `ujson`, which accepts a bare `NaN`, and took a payload that was never encoded. It reads strictly now and refuses anything but text or bytes. |
| Reply envelope | `_wrap_response`: `header` with an empty `reply_to`, the time, `json`, `utf8` and the literal agent value, and `data` with the fields of the reply. | Right. No change. |
| Correlation | A reply goes to the topic that its own request names in `reply_to`. Commands run in worker threads, so a slow one does not hold up the next. | Right. A test with two requests that are open at the same time proves it. |
| Status codes | 200 and 400, from `messages.py`. A request that cannot be parsed gets a log line and no reply, as before. | Right. No change. |
| Fields of the status, stop and heartbeat messages | `status`, `msg` and `data`; `status` and `msg`; `ts` in microseconds. | Right. A contract test pins them now. It allows more fields. |
| Synchronous stop | `_on_cmd_stop` did not pass `skip_order_cancellation` on, and a timeout was reported as one of the start command. | **Two defects from before the merge.** Changed in HB-4.1: both modes honour the flag, and the default is to cancel. The message names the stop and says that it was interrupted. |
| Reconnecting | One loop connects again after five seconds and renews the subscriptions. What was published in between waits in a queue. | Right. A test proves both. |
| Empty broker credentials | `_create_client` turns an empty user name or password into `None`. | Right. Every test replaced this method. One calls it now. |
| Starting and stopping the bridge | `hummingbot/client/command/mqtt_command.py`: with `mqtt_autostart`, a start that fails tries again after ten seconds, without a gateway in between. | **A defect from before the merge.** Such a start went on after `mqtt stop` and opened the bridge again, and after `mqtt restart` or `mqtt start` it replaced the gateway that had just connected. Changed in HB-4.1: a stop or a newer start ends it. |

### Stored records, audited in HB-4.1

`hummingbot/connector/markets_recorder.py`, `hummingbot/model/` and `hummingbot/strategy_v2/models/executors_info.py`. The
schema is unchanged.

| What | Staged files | Verdict |
|---|---|---|
| Executor records | `Executors.to_executor_info` builds the configuration again, so the new rules of upstream also judge what an older build has stored. | Records of the fork load with every field unchanged, and the new fields take their defaults. **One rejected record kept the strategy from starting.** Changed in HB-4.1: `MarketsRecorder` sets it aside with a log line and loads the others. |
| Positions, orders, fills and the orders that were still tracked | No rule is applied when they are read. | Right. No change. |
| Exchange order IDs that a connector gets at the start | The 2,000 oldest orders of the configuration and the market. A connector records a fill that it has missed only for an order it knows. | **A defect from before the merge.** With more than 2,000 orders in the database, the newest were missing after a restart, and such a fill of one of them was not recorded. Changed in HB-4.1: the connector gets the 2,000 orders that changed last and those that have not ended. |
| Liquidity executor records of the fork | They have no `lp_provider`, which upstream requires. | They are set aside. The owner does not run this executor. |

## Order executor (audited in HB-2.2 and HB-2.3; owner decisions D2 and D4)

`hummingbot/strategy_v2/executors/order_executor/order_executor.py`, 6 hunks:

| Hunk | Resolution |
|---|---|
| 1 | Union of the new attributes: upstream's `_shutdown_ticks`, `_slippage_pct` and `MAX_SHUTDOWN_TICKS`, the fork's two shutdown timestamps. The retry counters are dropped here because upstream moved them to `ExecutorBase`. |
| 2 | Fork's `_warn_shutdown_pending` and `_order_json_safe` kept. The fork's `evaluate_max_retries` is not kept here; see hunk 4. |
| 3 | Fork's safe JSON for the held order, plus upstream's extension that also holds every earlier partial fill, written with the safe JSON helper. |
| 4 | Fork's `_aggregate_fills`, upstream's `_widen_slippage_if_that_was_it`, and **one** `evaluate_max_retries` composed from both: it stops only while RUNNING and with no current order (fork), and on stopping it holds partial fills as POSITION_HOLD, FAILED only when nothing filled (upstream). |
| 5, 6 | Union in `get_custom_info`: the fork's exact fill accounting fields and upstream's execution fields. |

Outside the hunks, in `control_shutdown_process`: upstream's executor-level forced stop after
`MAX_SHUTDOWN_TICKS` for an order that is neither open nor filled was removed, per D2. During normal trading
the executor keeps such an order and repeats its warning. The bounded wait and forced stop happen only in
`ExecutorOrchestrator.stop()`, which calls `force_stop_with_position_hold()`.

## Other executors (audited in HB-3.1 and HB-3.2)

| File | Hunks | Resolution |
|---|---|---|
| `.../position_executor/position_executor.py` | 3 | 1: fork's five state attributes kept, retry counters dropped (now in the base class). 2: fork's `evaluate_max_retries` override kept (`>=` and the structured failure log). 3: both barrier rules: the fork's eligibility test on the amount to close with its partial-fill log, and upstream's return after each barrier control once the executor is no longer RUNNING. Audited in HB-3.1: hunks 1 and 3 stand. The override of hunk 2 keeps `>=` and the log, but it stops only while RUNNING, waits for every order that can still fill, and holds what has filled. |
| `.../grid_executor/grid_executor.py` | 1 | Fork's guarded grid-level generation, `start` guard and suspended-barrier warning kept; retry counters dropped. |
| `.../grid_executor/data_types.py` | 1 | Both validators kept: the fork's `validate_grid_geometry` and upstream's `validate_grid`. The fork's two limit-price side checks now apply only when `limit_price > 0`, because upstream treats 0 as "no limit". |
| `.../dca_executor/dca_executor.py` | 1 | Fork's amount validation and suspended-barrier warning kept; retry counters dropped. |
| `.../xemm_executor/xemm_executor.py` | 1 | Fork's warning timestamp kept; retry counters dropped. |
| `.../executors_simulator/position_executor_simulator.py` | 1 | Fork side (comment only; both sides charge fees on both legs). |

### Audit of HB-3.2

The audit read the staged files, the table above and `upgrade/PRESERVATION_MANIFEST.md`. It had no access to the Git
history, so "changed by" comes from those two records and from the comments in the code, not from a new comparison with
both parents. The verdict is about the staged file. "Changed in HB-3.2" says what this phase did about it.

`hummingbot/strategy_v2/executors/grid_executor/grid_executor.py`

| Changed by | What | Staged file | Verdict |
|---|---|---|---|
| Fork (2dad9460c) | Levels are generated last and guarded, and `start` ignores an executor that failed while it was created. | Kept | Right. |
| Fork (2dad9460c) | Barriers are suspended, with a warning, while there is no price. | Kept | Right. |
| Upstream | The retry counters moved to `ExecutorBase`; the configuration validates itself. | Upstream | Right. |
| Upstream | The base loop calls `evaluate_max_retries()` after every turn. | The grid had no version of its own. | **Defect of the merge.** The grid ended as FAILED with filled levels and live orders. Changed in HB-3.2. |
| Both, before the merge | A cancelled or failed order was forgotten with what it had filled. A hold had only one order of each level. | Unchanged | **A filled amount was lost, or closed twice.** Changed in HB-3.2. |
| Both, before the merge | A completed round forgot what it had not closed, and a fill that was reported for it later. A held grid reported no volume and no fees. | Unchanged | **A filled amount was lost.** Changed in HB-3.2. |

`hummingbot/strategy_v2/executors/grid_executor/data_types.py`

| Changed by | What | Staged file | Verdict |
|---|---|---|---|
| Fork (9f847942b) | `validate_grid_geometry`: finite prices, start above zero, start below end, limit on the losing side. | Kept, with the limit checks only above zero | The check for finite prices is needed, because upstream's checks compare the prices. The others were plain copies of upstream's. Removed in HB-3.2. |
| Upstream | `validate_grid`: the same range and side, and all the other fields. | Kept | Right. The only version now. |
| Both | A limit price of zero. The fork rejected it for a SELL grid. | Zero means "no limit" for both sides | Right. `GridExecutor.limit_price_condition` skips a limit of zero for both sides, so configuration and executor agree. `TestZeroLimitPriceOfAGrid` proves it. |

`hummingbot/strategy_v2/executors/dca_executor/dca_executor.py`

| Changed by | What | Staged file | Verdict |
|---|---|---|---|
| Fork (2dad9460c) | All state exists before the check of the amounts can fail. Barriers are suspended while there is no price. | Kept | Right. |
| Upstream | The retry counters moved to `ExecutorBase`; the configuration validates itself. | Upstream | Right. |
| Both, before the merge | Its own `evaluate_max_retries` (`>=`) ended it as FAILED. | Kept | **Defect.** It ignored live orders and fills, and since the merge it also runs while the executor shuts down. `>=` stays. Changed in HB-3.2. |
| Both, before the merge | A failed order left its list with what it had filled, and the next order took its level from the length of that list. | Unchanged | **A filled amount was lost, and a level could be bought twice.** Changed in HB-3.2. |
| Both, before the merge | The close price included close orders without a fill. A market order has no price, so the profit and the volume were not a number, and were reported as zero. | Unchanged | **Defect.** Changed in HB-3.2. |

`hummingbot/strategy_v2/executors/xemm_executor/xemm_executor.py`

| Changed by | What | Staged file | Verdict |
|---|---|---|---|
| Fork (97aa74428) | No maker order for a target price that makes no sense, with a warning at most every 30 seconds. A shutdown with a missing leg does not raise. | Kept | Right. |
| Upstream | The retry counters moved to `ExecutorBase`; the configuration validates itself. | Upstream | Right. |
| Upstream | The base loop calls `evaluate_max_retries()` after every turn. | XEMM had no version of its own. | **Defect of the merge.** It ended as FAILED with a filled maker order that was not hedged. Changed in HB-3.2. The rest of the file belongs to HB-3.2b. |
| Both, before the merge | A lost order counted as failed: a lost hedge was placed again, and a lost maker order was replaced and never hedged. The next hedge was for the whole amount, also if the failed one had filled partly. | Unchanged | **An amount could be traded twice, or not be hedged.** Changed in HB-3.2. |

`hummingbot/strategy_v2/executors/arbitrage_executor/arbitrage_executor.py`

| Changed by | What | Staged file | Verdict |
|---|---|---|---|
| Fork (97aa74428) | A failure is counted before the next order is placed, so a burst of failures cannot pass the limit. | Kept, reading `_max_retries` | Right. The two reads of the removed `max_retries` were corrected at staging, and the two tests that still read it in HB-3.2. |
| Upstream | The retry limit moved to `ExecutorBase`. | Upstream | Right. The executor counts in `_cumulative_failures` and never in `_current_retries`, so the evaluation of the base loop never ends it. |
| Both, before the merge | Past the limit it ended as FAILED at once. A failed order was replaced for the whole amount, also when it was only lost or had filled partly. | Unchanged | **A filled leg was dropped, and a leg could be traded twice.** Changed in HB-3.2. |
| Both, before the merge | Events were matched by the order ID alone, and `InFlightOrder.is_filled` completed a leg whose order was still live. | Unchanged | **Two exchanges can give the same ID, and what filled last was lost.** Changed in HB-3.2, the first point in XEMM too. |

`hummingbot/strategy_v2/backtesting/executors_simulator/position_executor_simulator.py`

| Changed by | What | Staged file | Verdict |
|---|---|---|---|
| Both | The fee of both legs. | `2 * trade_cost`, once | Right. |
| Fork (85363be9d) | No KeyError when the trailing stop never triggers. | Kept | Right. |
| Staged file | A stop loss fills at the stop price, or at the open of a bar that opens beyond it. | Applied once: it replaces the result of the bar and is not added to it. | Right. 1 ETH bought at 100, a stop of 5 % and a fee of 0.1 % give -5.2, fees of 0.2 and a volume of 200. The SELL side gives the same. No change. |

The retry evaluation, for every executor of this phase and `twap_executor.py`:

| Executor | Before HB-3.2 | Now |
|---|---|---|
| Grid | Base version: FAILED, whatever it held | Its own: `ExecutorBase._end_at_retry_limit` |
| DCA | Own version: FAILED, whatever it held | `ExecutorBase._end_at_retry_limit` |
| TWAP | Own version: FAILED, whatever it held | `ExecutorBase._end_at_retry_limit` |
| XEMM | Base version: FAILED, whatever it held | FAILED only if it owns no order and no fill. Otherwise it stays, and places no more orders. |
| Arbitrage | Own counter, checked in `control_task`: FAILED, whatever it held | The same rule as XEMM, in `_end_past_retry_limit` |

`_end_at_retry_limit` cancels every order that can still fill, and waits for it in SHUTTING_DOWN. After that, what has
filled ends as POSITION_HOLD, and FAILED means that nothing has filled. XEMM and arbitrage cannot end as POSITION_HOLD,
because a held position has one connector and one pair. At a bot-level stop the orchestrator makes a position for each of
their two markets (HB-3.3, see the row of `stop` below).

The limits differ, as they did before: DCA stops at `>=`, the others at `>`.

`hummingbot/strategy_v2/executors/twap_executor/twap_executor.py` had one more defect from before the merge: a maker order
that rested for too long was replaced in the same tick in which its cancel was asked for, so both could fill. The next one
now waits for the end of the old one. Changed in HB-3.2.

## Orchestrator and strategy base (audited in HB-3.3; owner decision D2)

`hummingbot/strategy_v2/executors/executor_orchestrator.py`, 7 hunks:

| Hunk | Resolution |
|---|---|
| 1, 2 | Upstream side: upstream's `PositionHold` now tracks realized profit incrementally and restores it from the stored position, which is what the fork's `realized_pnl_offset` did. The fork's leftover offset assignment in the reload path was removed. |
| 3 | Union of the new attributes. |
| 4 | Fork's `add_wallet_position` and upstream's `_executors_shutdown_signature`. Upstream's `_all_executors_done` is not added: the fork's exception-tolerant one stays the only definition. |
| 5 | Per D2: upstream's bot-level stop (leave SHUTTING_DOWN executors alone, wait while there is progress, then `force_stop_with_position_hold()` for what is unfinished and convert held exposure to positions), followed by the fork's two independently guarded stores. |
| 6, 7 | Fork's `try` wrapper with upstream's not-a-number guard on the mid price. |

Outside the hunks: a duplicated `RunnableStatus` import was removed.

`hummingbot/strategy/strategy_v2_base.py`, 3 hunks (status display): the fork's "Fees" column and total kept;
"Volume Traded" takes upstream's format without the dollar sign. The rest of the file merged without conflict
and is audited as a whole below.

### Audit of HB-3.3

Like the audit of HB-3.2, this one had no access to the Git history. "Changed by" comes from the table above, from
`upgrade/PRESERVATION_MANIFEST.md` and from the comments in the code.

`hummingbot/strategy_v2/executors/executor_orchestrator.py`

| Changed by | What | Staged file | Verdict |
|---|---|---|---|
| Fork (dd88b0d3e, 4408c0fde) | `add_wallet_position`: a position from the wallet. | Kept. It set only the buy and sell totals, with a quote amount that is not a number. | **Defect of the merge.** Upstream reports a position from its net amount and entry price, so a seeded one was reported as zero. Changed in HB-3.3. |
| Upstream | `_create_initial_positions`: the initial positions of the configuration, once, at the mid price. | Upstream | **Defect.** The price was not checked, and there was no second try. Both kinds of seed use `_seed_position` now. Two entries for one position became two positions with one row, and an entry that cannot be used hid the saved position; `_prepare_initial_positions` adds up the first and leaves out the second. Changed in HB-3.3. |
| Fork (dd88b0d3e) | Each controller takes what it needs from the whole balance of the wallet. | Kept | **Two controllers got the same coins.** `add_wallet_position` gives out only what no position has yet of the available balance, which is what the controller measures as well. Changed in HB-3.3. |
| Upstream | `PositionHold` adds up its realized profit and restores it from its row. | Upstream | Right. The saved profit is the starting value, so it counts once. |
| Fork (47c714a19) | The report subtracts the fees of a position from its profit. | Kept | Right. The profit of a position and of its row is gross. `upgrade/TEST_DISPOSITION.md` has the proof. |
| Upstream | A held liquidity executor reports its own swap volume, because its position does not have it. | Upstream | Right for the volume. **The fee was counted twice**, because the position has it. Changed in HB-3.3. |
| Upstream | `stop`: executors that are shutting down are left alone, the wait goes on while there is progress, 30 seconds at most, and what is unfinished is stopped with its fills held. The limit is longer only if a strategy sets `max_executors_close_attempts` above 15. | Upstream | Right, as D2 wants. **The reads were not guarded**, so one executor that raised kept all others from being stopped and stored. Another fill did not count as progress, and the limit counted polls, not time. No sleep goes beyond the limit now. **What XEMM and arbitrage had traded was in no position**, and their open orders were not all cancelled. The orchestrator now cancels them and makes a position for each of the two markets. Changed in HB-3.3. |
| Upstream | `create_executor`: the time of a configuration can be missing, if it was left out. | Upstream | **Defect.** The executor traded, but every report of it raised an error. The time is set now. Changed in HB-3.3. |
| Fork (6b4479da6) | `_all_executors_done`: an executor that raises counts as done. | Kept, the only definition | Right. The wait must not depend on it. What happens to it afterwards is decided apart from that: if it does not say that it is done, it is stopped. |
| Fork (6b4479da6) | Two stores, each guarded on its own and for each row. | Kept | Right. The log now names what was not stored. |
| Both, before the merge | `store_executor` dropped an executor that could not be written. | Unchanged | **Volume, fees and profit left the report.** Changed in HB-3.3. |
| Both, before the merge | The first action for a controller that is added later emptied its lists of executors and positions. | Unchanged | A position that it had by then was lost. `_register_controller` keeps what is there. Changed in HB-3.3. |
| Fork (b931ad8c3, ea34925e6, 7e6d37fc3, 5ed2d9557) | Budget check before an order is placed: a price that is missing has a reason of its own, a level is made smaller on a copy of its configuration, and the controller is told. | Kept | Right. No change. |
| Fork (8209a5cd9, 5b3991279) | No new executor for a connector, pair and side while an older one shuts down, however long that takes. | Kept | Right. No change. |

`hummingbot/strategy/strategy_v2_base.py`

| Changed by | What | Staged file | Verdict |
|---|---|---|---|
| Fork | Budget checks | They are not in this file. `on_tick` hands all actions of a tick to `ExecutorOrchestrator.execute_actions` in one call, which is what the check needs. | Right. |
| Fork | Deferral of new executors while others shut down | The same: `determine_executor_actions` gives stops, then stores, then new executors, and `execute_actions` defers. The actions of the controllers go through it as well. | Right. |
| Fork (4408c0fde) | Start-up gate: the controllers wait until the wallet has been read, and see the new position before they act. | Kept | Right. It did not wait for the initial positions of upstream, which can now come later, so it does. New executors that the strategy itself proposes did not pass it; `on_tick` holds them back until it opens. Changed in HB-3.3. |
| Fork (dd88b0d3e) | `_seed_wallet_balances`: once, for market making controllers on spot markets, and again if there is no price. | Kept | It did not pass the price on, and a lookup that raised ended the seeding for good. Changed in HB-3.3. |
| Fork (3be11a1cc) | The MQTT publisher is armed at the start and on every tick, also for a new bridge. | Kept, called from `start` and `on_tick` | Right. No change. |
| Fork (9cc64e872, 2bbcf3c23) | A broken controller file is skipped, and one controller without candles does not stop the others. | Kept | Right. No change. |
| Upstream | `tick`: the initial positions are created when the connectors are ready, and nothing trades in that tick. | Upstream | Right for the first try. `tick` tries again now, before `on_tick`, for a market without a price. Changed in HB-3.3. |
| Upstream | `on_stop`: controllers first, then the queue of actions, then the markets are registered again if the teardown was faster, then the executors, and only after them the prices. | Upstream | Right. The executors and positions are stored while prices and markets are still there. The second `store_all_executors` finds nothing to do. But the ladder booked its last fills before its orders were cancelled. The stop now ends the control loops first, waits for them, and lets every controller book after the executors have stopped and before the prices do. Changed in HB-4.3. |
| Both | Status display and reports | Fees in a column of their own | Right. `update_executors_info` keeps the last reports if new ones cannot be made. No change. |

## Tests (audited in HB-3.1 and HB-3.2)

| File | Hunks | Resolution |
|---|---|---|
| `test/.../position_executor/test_position_executor.py` | 1 | Union: the fork's two market-close tests, then upstream's six tests. |
| `test/.../grid_executor/test_grid_executor.py` | 1 | Fork side (comment above the limit price both sides have). |
| `test/hummingbot/strategy_v2/backtesting/conftest.py` | 1 | Both: the fork's fixtures, with upstream's optional-dependency patch placed before the Hummingbot imports. |
| `test/hummingbot/strategy/hedge/test_hedge_start.py` | 1 | One connector configuration: the fork's `ExchangeBase()` constructor (the merged class takes no client config) with upstream's connector names. |

## Changes outside the 30 conflicted files

Git merged these files without conflict, but the merged text was wrong or contradicted a rule above. Each is
audited in the phase named.

| File | Change | Why | Phase |
|---|---|---|---|
| `hummingbot/strategy_v2/executors/arbitrage_executor/arbitrage_executor.py` | Two fork-added reads of `self.max_retries` changed to `self._max_retries`. | Upstream moved the retry limit into `ExecutorBase` as `_max_retries`; the public attribute no longer exists, so an order-failed event raised `AttributeError`. | HB-3.2 |
| `test/hummingbot/strategy/hedge/test_hedge_start.py` | Outside the hunk, the fork-added test's `ascend_ex` references changed to `gate_io`. | Upstream deleted the AscendEx connector; the shared fixture offers `gate_io` in its place. | HB-3.2 |
| `test/hummingbot/strategy_v2/controllers/test_hbstratfix_p5_pmm_mister.py` | Moved to `patches/unapplied/` (as a `.txt` file so it is not collected). | It tests the fork's hardening of `pmm_mister`, which is retired in favour of upstream's file. | HB-1.2 |
