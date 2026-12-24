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
| `setup/environment.yml` | 1 | Upstream's pip list (injective 1.14, decibel, aptos, solders, lighter) with the fork's comment and a single `aiomqtt>=2.0.0` line. |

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
| `.../grid_executor/data_types.py` | 1 | Both validators kept: the fork's `validate_grid_geometry` and upstream's `validate_grid`. The fork's two limit-price side checks now apply only when `limit_price > 0`, because upstream treats 0 as "no limit". Provisional. |
| `.../dca_executor/dca_executor.py` | 1 | Fork's amount validation and suspended-barrier warning kept; retry counters dropped. |
| `.../xemm_executor/xemm_executor.py` | 1 | Fork's warning timestamp kept; retry counters dropped. |
| `.../executors_simulator/position_executor_simulator.py` | 1 | Fork side (comment only; both sides charge fees on both legs). |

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
and is audited as a whole in HB-3.3.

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
