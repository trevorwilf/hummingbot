"""One order per rung, checked against the orders held by the loopback exchanges."""
import asyncio
import time
import unittest
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from test.hummingbot.connector.exchange.crypto_com.crypto_com_dialect import CryptoComOrdersTestCase
from test.hummingbot.connector.exchange.robinhood.robinhood_dialect import RobinhoodOrdersTestCase
from test.hummingbot.connector.exchange.webull.test_webull_orders import WebullOrdersTestCase
from test.hummingbot.connector.test_books_after_a_crash import FileBooks
from test.hummingbot.strategy_v2.controllers import test_range_inventory_ladder_preflight_retry as H

from hummingbot.connector.exchange.nonkyc import nonkyc_constants
from hummingbot.core.data_type.common import PriceType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.strategy_v2.executors.order_executor.data_types import ExecutionStrategy
from hummingbot.strategy_v2.executors.order_executor.order_executor import OrderExecutor
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executor_actions import StopExecutorAction
from range_inventory_ladder import RungPace


class TestPace(unittest.TestCase):
    def test_flat_then_double_then_fifteen_minutes(self):
        pace = RungPace()
        now = 10
        for number, delay in enumerate([15, 15, 30, 60, 120, 240, 480, 900, 900], 1):
            self.assertTrue(pace.ready(now))
            self.assertEqual(number == 3, pace.attempted(now, 15, 2))
            self.assertEqual(number, pace.attempts)
            self.assertFalse(pace.ready(now + delay - 0.01))
            now += delay
            self.assertEqual(now, pace.next_try)

    def test_an_observation_resets_only_its_rung(self):
        first, second = RungPace(), RungPace()
        for pace in first, second:
            pace.attempted(0, 10, 1)
            self.assertTrue(pace.attempted(10, 10, 1))
        first.observed()
        self.assertTrue(first.ready(11))
        self.assertFalse(second.ready(11))
        self.assertFalse(first.attempted(11, 10, 1))
        self.assertTrue(first.attempted(21, 10, 1))
        self.assertEqual((41, 30), (first.next_try, second.next_try))


class _LadderRun:
    def start_ladder(self, x, pair, quote, base, **settings):
        self.assertTrue(x.ready)
        self.assertFalse(x.is_balance_settling)
        h = H._Harness()
        h.setUp()
        self.addCleanup(h.doCleanups)
        self.start_time = self.now
        self.elapsed = 0
        md = MarketDataProvider({x.name: x})
        md.time = lambda: self.start_time + self.elapsed
        options = dict(connector_name=x.name, trading_pair=pair, total_amount_quote=D("101"),
                       buy_prices=[100], buy_amounts_pct=[1], sell_prices=[110], sell_amounts_pct=[1],
                       fee_rate=D("0.01"), diagnostic_log_enabled=False, event_refresh_enabled=True,
                       passive_order_placement=True, cancel_disabled_side_orders=True, out_of_range_action="dormant")
        options.update(settings)
        self.ctrl = h._build(md, **options)
        if quote is not None:
            h._init_state(self.ctrl, owned_quote=quote, owned_base=base, seed_value=quote + base * D(100))
        self.addCleanup(self.ctrl.stop_awaiting_late_fills)
        self.attach_strategy()
        self.history = []

    def attach_strategy(self):
        md = self.ctrl.market_data_provider
        pair = self.ctrl.config.trading_pair
        x = md.get_connector(self.ctrl.config.connector_name)
        self.strategy = SimpleNamespace(
            connectors=md.connectors, market_data_provider=md, controllers={self.ctrl.config.id: self.ctrl},
            current_timestamp=md.time(), markets={x.name: {pair}},
            buy=lambda name, pair, amount, kind, price, pos: x.buy(pair, amount, kind, price),
            sell=lambda name, pair, amount, kind, price, pos: x.sell(pair, amount, kind, price))
        self.executors = []

    async def cycle(self, elapsed):
        self.elapsed = elapsed
        self.strategy.current_timestamp = self.start_time + elapsed
        self.ctrl.executors_info = [e.executor_info for e in self.executors]
        await self.ctrl.update_processed_data()
        return self.ctrl.determine_executor_actions()

    async def send(self, action):
        cfg = action.executor_config
        self.assertTrue(cfg.single_order)
        executor = OrderExecutor(self.strategy, cfg, update_interval=0)
        self.executors.append(executor)
        executor._status = RunnableStatus.RUNNING
        executor.register_events()
        self.addCleanup(executor.stop_awaiting_late_fills)
        await executor.control_task()
        return executor


class _PolledRun(_LadderRun):
    async def asyncSetUp(self):
        async with asyncio.timeout(20):
            await super().asyncSetUp()

    async def quote(self, bid, ask):
        x = self.connector
        self.stand_in.set_quote(getattr(self, "SYMBOL", self.PAIR), bid, ask, last=bid)
        await getattr(self, "update_quotes", x._update_quotes)([self.PAIR])
        tracker = x.order_book_tracker
        for pair in x.trading_pairs:
            tracker._order_books[pair] = await x._orderbook_ds.get_new_order_book(pair)
        tracker._order_books_initialized.set()

    async def ladder(self, *, quote=101, base=0, bid=101, ask=102, **settings):
        x = self.connector
        self.coin = self.PAIR.split("-")[0]
        self.stand_in.set_balance("USD", 3000, 3000)
        self.stand_in.set_balance(self.coin, 3, 3)
        await self.quote(bid, ask)
        await x._status_polling_loop_fetch_updates()
        self.start_ladder(x, self.PAIR, quote, base, **settings)

    async def execute(self, action, state=OrderState.OPEN):
        cfg = action.executor_config
        executor = await self.send(action)
        info = executor.get_custom_info()
        if state is None:
            self.assertEqual("not_sent", info["order_end"])
            self.assertFalse(info["order_was_sent"])
            return
        self.assertTrue(info["order_was_sent"])
        oid = info["order_id"]
        order = await self.outcome_of(oid)
        self.assertEqual(state, order.current_state)
        if state == OrderState.OPEN:
            actual = self.stand_in.orders[oid]
            self.assertFalse(actual.is_ended)
            self.assertEqual((cfg.price, cfg.amount), (actual.price, actual.amount))
            self.history.append((self.elapsed, cfg.level_id, actual.price, actual.amount))
        else:
            self.assertEqual("refused", executor.get_custom_info()["order_end"])
            self.assertEqual(RunnableStatus.TERMINATED, executor.status)
            self.assertNotIn(oid, self.stand_in.orders)
        return oid

    def assert_book(self, expected, quote, base):
        orders = [o for o in self.stand_in.orders.values() if not o.is_ended]
        self.assertEqual(sorted(expected), sorted((o.price, o.amount) for o in orders))
        self.assertEqual({o.client_order_id for o in orders}, set(self.connector.in_flight_orders))
        self.assertEqual((D(quote), D(base)), (D(self.ctrl._state["owned_quote"]), D(self.ctrl._state["owned_base"])))

    def refuse(self):
        if isinstance(self, RobinhoodOrdersTestCase):
            self.stand_in.refuse_next(self.PLACE, 400, "validation_error")
        elif isinstance(self, WebullOrdersTestCase):
            self.stand_in.refuse_next(self.dialect.PLACE_PATH, 417, "TRADING_SESSION_MUST_BE_CORE")
        else:
            self.stand_in.refuse_next(self.dialect.PLACE_PATH, 400, "318")


class _OnExchange(_PolledRun):
    SELL_FROM_ONE = D(1)

    async def test_04_disabled_side_keeps_the_resting_order_and_never_replaces_it(self):
        await self.ladder(cancel_disabled_side_orders=False)
        action, = await self.cycle(0)
        oid = await self.execute(action)
        self.ctrl.config.enable_buys = self.ctrl.config.enable_sells = False
        self.assertEqual([], await self.cycle(1))
        self.assert_book([(100, 1)], 101, 0)
        self.stand_in.fill(oid, "0.2", 100, "0.10")
        self.stand_in.end_order(oid, self.dialect.CANCELED)
        self.assertTrue(await self.read())
        self.assertEqual("cancelled", self.executors[0].get_custom_info()["order_end"])
        await self.executors[0].control_task()
        self.assertEqual([], await self.cycle(20))
        self.assert_book([], "80.90", "0.2")
        self.assertEqual([oid], list(self.stand_in.orders))

    async def test_05_refusal_and_passivity_change_require_a_new_plan(self):
        await self.ladder()
        self.refuse()
        first, = await self.cycle(0)
        await self.execute(first, OrderState.FAILED)
        await self.quote(98, 99)
        await self.connector._update_balances()
        await self.executors[0].control_task()
        self.assertEqual([], await self.cycle(15))
        self.assert_book([], 101, 0)
        await self.quote(101, 102)
        stale, = await self.cycle(16)
        await self.quote(100, 101)
        await self.execute(stale, None)
        self.assertEqual(1, self.ctrl._pace["buy_100"].attempts)
        await self.quote(101, 102)
        fresh, = await self.cycle(17)
        self.assertNotEqual(first.executor_config.id, fresh.executor_config.id)
        await self.execute(fresh)
        self.assert_book([(100, 1)], 101, 0)
        self.assertEqual([(17, "buy_100", D(100), D(1))], self.history)

    async def test_18_equal_rounded_sells_merge_before_the_passive_test_and_sharing(self):
        await self.ladder(quote=0, base=1, bid=99, ask="100.01", buy_prices=[95],
                          sell_prices=[D("100.011"), D("100.019")], sell_amounts_pct=[1, 2])
        self.assertEqual([], await self.cycle(0))
        await self.quote(99, 100)
        self.ctrl._mark_side_dirty("sell", "global_timer")
        only, = await self.cycle(1)
        self.assertEqual("sell_100.011", only.executor_config.level_id)
        await self.execute(only)
        self.assert_book([(D("100.01"), self.SELL_FROM_ONE)], 0, 1)


class TestRobinhoodPlan(_OnExchange, RobinhoodOrdersTestCase):
    PAIR = "BTC-USD"

    async def test_refresh_before_individual_lookup_replaces_each_confirmed_cancel(self):
        await self.ladder(quote=202, buy_prices=[100, 80], buy_amounts_pct=[1, 1], executor_refresh_time=10)
        both = [(100, 1), (80, D("1.25"))]
        far = [(80, D("2.5"))]
        for action in await self.cycle(0):
            await self.execute(action)
        self.assert_book(both, 202, 0)

        for t, bid, expected in ((10, 100, far), (20, 101, both)):
            # The changed-orders list covers all the buys. None has had a
            # separate lookup when the timer changes the set of passive rungs.
            self.assertTrue(await self.read())
            self.assertFalse(self.connector._shown_orders)
            await self.quote(bid, 102)
            live = [e for e in self.executors if e.status == RunnableStatus.RUNNING]
            stops = await self.cycle(t)
            self.assertEqual([e.config.id for e in live], [s.executor_id for s in stops])
            self.assertEqual(1, self.ctrl._pace["buy_80"].attempts)
            for executor in live:
                executor.early_stop()
                oid = executor.get_custom_info()["order_id"]
                await self.connector._execute_cancel(self.PAIR, oid)
                self.assertEqual("cancelled", executor.get_custom_info()["order_end"])
                self.assertNotIn(oid, self.connector.accepted_cancellations)
            await self.connector._update_balances()
            for action in await self.cycle(t + 1):
                await self.execute(action)
            self.assert_book(expected, 202, 0)
            pace = self.ctrl._pace["buy_80"]
            self.assertEqual((1, self.start_time + t + 16), (pace.attempts, pace.next_try))
        self.assertEqual([(0, "buy_100", 100, 1), (0, "buy_80", 80, D("1.25")),
                          (11, "buy_80", 80, D("2.5")), (21, "buy_100", 100, 1),
                          (21, "buy_80", 80, D("1.25"))], self.history)
        self.assertEqual(5, len(self.sent_orders()))

    async def test_outside_cancel_racing_a_stop_keeps_the_delay_before_lookup(self):
        await self.ladder(executor_refresh_time=5)
        first, = await self.cycle(0)
        oid = await self.execute(first)
        self.ctrl.config.enable_buys = False
        stop, = await self.cycle(1)
        self.assertEqual(first.executor_config.id, stop.executor_id)
        self.executors[0].early_stop()
        self.stand_in.end_order(oid, self.dialect.CANCELED)
        await self.connector._execute_cancel(self.PAIR, oid)
        self.assertEqual("cancelled", self.executors[0].get_custom_info()["order_end"])
        await self.connector._update_balances()
        self.ctrl.config.enable_buys = True
        for t in (2, 5, 14):
            self.assertEqual([], await self.cycle(t))
            self.assert_book([], 101, 0)
        retry, = await self.cycle(15)
        self.assertNotEqual(oid, await self.execute(retry))
        self.assertEqual(2, self.ctrl._pace["buy_100"].attempts)
        self.assertEqual([(0, "buy_100", 100, 1), (15, "buy_100", 100, 1)], self.history)
        self.assert_book([(100, 1)], 101, 0)


class TestCryptoComPlan(_OnExchange, CryptoComOrdersTestCase):
    # One coin must cover the sell and its possible 1% charge in base.
    SELL_FROM_ONE = D("0.9900")

    async def test_pending_acknowledgement_keeps_the_clock_until_active(self):
        await self.ladder()
        first, = await self.cycle(0)
        oid = await self.execute(first)
        self.stand_in.orders[oid].state = "PENDING"
        self.assertTrue(await self.read())
        self.assertEqual([], await self.cycle(1))
        pace = self.ctrl._pace["buy_100"]
        self.assertEqual((1, self.start_time + 15), (pace.attempts, pace.next_try))
        self.stand_in.orders[oid].state = "ACTIVE"
        self.assertTrue(await self.read())
        self.assertEqual([], await self.cycle(2))
        self.assertEqual((0, 0), (pace.attempts, pace.next_try))
        self.assert_only_these_were_sent(oid)
        self.assert_book([(100, 1)], 101, 0)


class TestWebullPlan(_OnExchange, WebullOrdersTestCase):
    async def test_watchdog_after_buy_cooldown_lapses_while_buys_are_off(self):
        await self.ladder(buy_cooldown_time=30, empty_side_watchdog_seconds=60, executor_refresh_time=600)
        first, = await self.cycle(0)
        oid = await self.execute(first)
        self.stand_in.fill(oid, 1, 100, 1)
        self.stand_in.set_balance("USD", 2899, 2899)
        self.stand_in.set_balance(self.coin, 4, 4)
        self.assertTrue(await self.read())
        self.assertEqual([], await self.cycle(1))  # book before the request that releases the refresh
        await self.connector._update_balances()
        sell, = await self.cycle(1)
        sell_id = await self.execute(sell)
        self.assertTrue(self.ctrl._buy_cooldown_armed)
        self.assertIn("buy_100", self.ctrl._filled_levels)
        self.assert_book([(110, 1)], 0, 1)

        self.ctrl.config.enable_buys = False
        self.assertEqual([], await self.cycle(2))
        self.assertEqual([], await self.cycle(31))
        self.assertFalse(self.ctrl._buy_cooldown_armed)
        self.assertFalse(self.ctrl._buy_side_dirty)
        self.assertNotIn("buy_100", self.ctrl._filled_levels)
        self.stand_in.fill(sell_id, 1, 110, "1.10")
        self.stand_in.set_balance("USD", "3007.90", "3007.90")
        self.stand_in.set_balance(self.coin, 3, 3)
        self.assertTrue(await self.read())
        await self.connector._update_balances()
        self.assertEqual([], await self.cycle(32))
        self.assert_book([], "108.90", 0)

        self.ctrl.config.enable_buys = True
        for t in (33, 92):
            self.assertEqual([], await self.cycle(t))
        replacement, = await self.cycle(93)
        self.assertNotEqual(oid, await self.execute(replacement))
        self.assertEqual([(0, "buy_100", 100, 1), (1, "sell_110", 110, 1),
                          (93, "buy_100", 100, D("1.0782"))], self.history)
        self.assert_book([(100, D("1.0782"))], "108.90", 0)

    async def fill_capped_sell(self):
        self.dialect.instruments[0]["max_trade_qty"] = "1"
        await self.connector._update_trading_rules()
        await self.ladder(quote=0, base=2, enable_buys=False, sell_cooldown_time=30, cooldown_time=10,
                          empty_side_watchdog_seconds=60, executor_refresh_time=600)
        first, = await self.cycle(0)
        oid = await self.execute(first)
        self.assert_book([(110, 1)], 0, 2)
        self.stand_in.fill(oid, 1, 110, "1.10")
        self.stand_in.set_balance("USD", "3108.90", "3108.90")
        self.stand_in.set_balance(self.coin, 2, 2)
        self.assertTrue(await self.read())
        await self.connector._update_balances()
        self.assertEqual([], await self.cycle(1))
        self.assertIn("sell_110", self.ctrl._filled_levels)
        self.assert_book([], "108.90", 1)

    async def test_disabling_sells_after_the_cooldown_trigger_aborts_the_pending_refresh(self):
        await self.fill_capped_sell()
        # Disable after the trigger, before the controller applies the refresh.
        self.elapsed = 31
        self.strategy.current_timestamp = self.start_time + self.elapsed
        await self.ctrl.update_processed_data()
        self.assertTrue(self.ctrl._sell_side_dirty)
        self.ctrl.config.enable_sells = False
        self.assertEqual([], self.ctrl.determine_executor_actions())
        self.assertFalse(self.ctrl._sell_side_dirty)

        self.ctrl.config.enable_sells = True
        for t in (32, 91):
            self.assertEqual([], await self.cycle(t))
        replacement, = await self.cycle(92)
        await self.execute(replacement)
        self.assertEqual([(0, "sell_110", 110, 1), (92, "sell_110", 110, 1)], self.history)
        self.assert_book([(110, 1)], "108.90", 1)

    async def test_switch_to_age_refresh_uses_only_the_level_cooldown(self):
        await self.fill_capped_sell()
        self.ctrl.config.event_refresh_enabled = False
        self.assertEqual([], await self.cycle(9))
        replacement, = await self.cycle(10)
        await self.execute(replacement)
        self.assertEqual([(0, "sell_110", 110, 1), (10, "sell_110", 110, 1)], self.history)
        self.assert_book([(110, 1)], "108.90", 1)

    async def test_watchdog_replaces_fill_after_empty_cooldown_refresh(self):
        self.dialect.instruments[0]["max_trade_amt"] = "1000"
        await self.connector._update_trading_rules()
        await self.ladder(quote=1515, enable_sells=False, buy_cooldown_time=30,
                          empty_side_watchdog_seconds=60, executor_refresh_time=600)
        first, = await self.cycle(0)
        oid = await self.execute(first)
        self.stand_in.fill(oid, 10, 100, 10)
        self.stand_in.set_balance("USD", 1990, 1990)
        self.stand_in.set_balance(self.coin, 13, 13)
        self.assertTrue(await self.read())
        await self.connector._update_balances()
        self.assertEqual([], await self.cycle(1))
        self.assertTrue(self.ctrl._buy_cooldown_armed)
        await self.quote(98, 99)
        self.assertEqual([], await self.cycle(31))
        self.assertFalse(self.ctrl._buy_cooldown_armed)
        self.assertFalse(self.ctrl._buy_side_dirty)
        self.assert_book([], 505, 10)

        await self.quote(101, 102)
        for t in (32, 91):
            self.assertEqual([], await self.cycle(t))
        replacement, = await self.cycle(92)
        self.assertNotEqual(oid, await self.execute(replacement))
        self.assertEqual([(0, "buy_100", 100, 10), (92, "buy_100", 100, 5)], self.history)
        self.assert_book([(100, 5)], 505, 10)

    async def test_disabling_buys_still_cancels_them_when_the_price_watch_does_not(self):
        await self.ladder(base=1, cancel_orders_on_market_data_hard_pause=False)
        buy, sell = await self.cycle(0)
        oid = await self.execute(buy)
        await self.execute(sell)
        with patch.object(self.ctrl.market_data_provider, "get_price_by_type", return_value=D("NaN")):
            self.assertEqual([], await self.cycle(1))
            self.assertEqual([], await self.cycle(901))
            self.assertTrue(self.ctrl._market_data_hard_pause)
            self.ctrl.config.enable_buys = False
            stop, = await self.cycle(902)
            self.assertEqual(buy.executor_config.id, stop.executor_id)
            self.executors[0].early_stop()
            await self.connector._execute_cancel(self.PAIR, oid)
            self.assertTrue(await self.read())
            self.assertEqual([], await self.cycle(903))
        self.assert_book([(110, 1)], 101, 1)
        self.assertEqual(2, len(self.sent_orders()))

    async def test_last_look_rejects_higher_collateral_even_with_a_shared_wallet(self):
        await self.ladder()
        original, = await self.cycle(0)
        self.assertEqual(1, original.executor_config.amount)
        # The wallet has 3000, but this ladder owns just 101. The old order
        # would now need 125. The veto leaves the next cycle free to try.
        self.ctrl.config.fee_rate = D("0.25")
        await self.execute(original, None)
        self.assertEqual(0, self.ctrl._pace["buy_100"].attempts)
        self.assertEqual(0, len(self.sent_orders()))
        fresh, = await self.cycle(1)
        await self.execute(fresh)
        self.assertEqual(1, len(self.sent_orders()))
        self.assert_book([(100, D("0.808"))], 101, 0)

    async def test_outside_cancel_after_partial_fill_and_cooldown(self):
        self.dialect.instruments[0]["max_trade_amt"] = "1000"
        await self.connector._update_trading_rules()
        await self.ladder(quote=1515, buy_cooldown_time=30, enable_sells=False)
        first, = await self.cycle(0)
        oid = await self.execute(first)
        self.stand_in.fill(oid, 4, 100, 4)
        self.stand_in.set_balance("USD", 2596, 1990)
        self.stand_in.set_balance(self.coin, 7, 7)
        self.assertTrue(await self.read())
        await self.connector._update_balances()
        self.assertEqual([], await self.cycle(1))
        self.assertTrue(self.ctrl._buy_cooldown_armed)
        # The cap still gives the same plan at the refresh. The remainder
        # stays on the exchange until someone else cancels it.
        self.assertEqual([], await self.cycle(31))
        self.assertFalse(self.ctrl._buy_cooldown_armed)
        self.assertFalse(self.ctrl._buy_side_dirty)
        self.assert_book([(100, 10)], 1111, 4)
        self.stand_in.end_order(oid, self.dialect.CANCELED)
        self.stand_in.set_balance("USD", 2596, 2596)
        self.assertTrue(await self.read())
        await self.connector._update_balances()
        replacement, = await self.cycle(32)
        self.assertNotEqual(oid, await self.execute(replacement))
        self.assertEqual([(0, "buy_100", 100, 10), (32, "buy_100", 100, 10)], self.history)
        self.assert_book([(100, 10)], 1111, 4)

    async def test_06_partial_fill_and_end_then_fill_of_a_new_executor(self):
        await self.ladder(quote=1010, buy_cooldown_time=30, enable_sells=False)
        action, = await self.cycle(0)
        oid = await self.execute(action)
        self.stand_in.fill(oid, 4, 100, 4)
        self.assertTrue(await self.read())
        self.assertEqual([], await self.cycle(1))
        self.assert_book([(100, 10)], 606, 4)
        self.assertEqual(D(606), self.ctrl.processed_data["active_buy_reserved_quote"])
        self.stand_in.end_order(oid, self.dialect.CANCELED)
        self.assertTrue(await self.read())
        await self.connector._update_balances()
        self.assertEqual([], await self.cycle(2))
        self.assertEqual([], await self.cycle(30))
        next_action, = await self.cycle(31)
        newer = await self.execute(next_action)
        self.assertNotEqual(oid, newer)
        self.assertNotEqual(action.executor_config.id, next_action.executor_config.id)
        self.stand_in.fill(newer, 2, 100, 2)
        self.assertTrue(await self.read())
        self.assertEqual([], await self.cycle(32))
        self.assertEqual([], await self.cycle(33))
        self.assert_book([(100, 6)], 404, 6)
        self.assertEqual(D(404), self.ctrl.processed_data["active_buy_reserved_quote"])
        self.assertEqual(0, self.ctrl.processed_data["free_buy_budget_quote"])

    async def test_partial_fill_while_switching_modes_reduces_the_exit(self):
        await self.ladder(quote=0, base=2, enable_buys=False, out_of_range_action="market_exit",
                          regime_dwell_seconds=0)
        first, = await self.cycle(0)
        oid = await self.execute(first)
        await self.quote(120, 121)
        stop, = await self.cycle(1)
        ordinary, = self.executors
        self.assertEqual(ordinary.config.id, stop.executor_id)
        ordinary.early_stop()
        self.stand_in.fill(oid, "0.5", 110, "0.55")
        self.assertTrue(await self.read())
        self.assertEqual([], await self.cycle(2))
        self.assert_book([(110, 2)], "54.45", "1.5")

        await self.connector._execute_cancel(self.PAIR, oid)
        self.assertTrue(await self.read())
        self.assertEqual("cancelled", ordinary.get_custom_info()["order_end"])
        self.stand_in.set_balance(self.coin, "2.5", "2.5")
        await self.connector._update_balances()
        exit_action, = await self.cycle(3)
        self.assertEqual(ExecutionStrategy.LIMIT, exit_action.executor_config.execution_strategy)
        await self.execute(exit_action)
        self.assertEqual([(0, "sell_110", 110, 2), (3, "sell_oob", 110, D("1.5"))], self.history)
        self.assert_book([(110, D("1.5"))], "54.45", "1.5")
        self.assertEqual(2, len(self.sent_orders()))

    async def test_07_only_the_ordinary_sell_during_return_dwell(self):
        await self.ladder(bid=120, ask=121, out_of_range_action="market_exit", regime_dwell_seconds=30)
        buy, = await self.cycle(0)
        oid = await self.execute(buy)
        self.stand_in.fill(oid, 1, 100, 1)
        self.stand_in.set_balance(self.coin, 4, 4)
        self.assertTrue(await self.read())
        self.assertEqual([], await self.cycle(9))
        await self.connector._update_balances()
        await self.quote(103, 105)
        sell, = await self.cycle(10)
        self.assertEqual("above_sell_range", self.ctrl.processed_data["price_regime"])
        self.assertEqual("between_ladders", self.ctrl._pending_price_regime)
        self.assertEqual("sell_110", sell.executor_config.level_id)
        await self.execute(sell)
        self.assert_book([(110, 1)], 0, 1)

    async def test_08_fee_on_resting_buy_cannot_fund_a_second_buy(self):
        await self.ladder(quote=1010, event_refresh_enabled=False, buy_prices=[110, 100],
                          buy_amounts_pct=[1, 1], sell_prices=[120], fee_rate=D("0.001"))
        first, = await self.cycle(0)
        oid = await self.execute(first)
        self.assertEqual(("USD", D(1010)), self.connector._holds[oid])
        self.stand_in.set_balance("USD", 3000, 1990)
        await self.connector._update_balances()
        await self.quote(111, 112)
        self.assertEqual([], await self.cycle(1))
        self.assertEqual(1010, self.ctrl.processed_data["active_buy_reserved_quote"])
        self.assertEqual(0, self.ctrl.processed_data["owned_quote_free"])
        self.assert_book([(100, 10)], 1010, 0)

    async def test_16_rule_loss_stops_once_before_readiness_and_executor_retries_once_per_minute(self):
        await self.ladder()
        action, = await self.cycle(0)
        oid = await self.execute(action)
        self.assertEqual([], await self.cycle(1))
        c = self.ctrl
        c.actions_queue = asyncio.Queue()
        c.executors_update_event.clear()
        c._startup_gate = asyncio.Event()
        self.connector._orderbook_ds._output = asyncio.Queue()
        self.dialect.instruments = [dict(row, status="CO") for row in self.dialect.instruments]
        await self.connector._update_trading_rules()
        self.assertFalse(c.market_data_provider.ready)
        before = c._cycles_seen
        for self.elapsed in (2, 901, 902, 903, 1100):
            await c.control_task()
            self.assertEqual(before, c._cycles_seen)
            self.assertEqual(int(self.elapsed >= 902), c.actions_queue.qsize())
        self.assertTrue(c._market_data_hard_pause)
        stop, = c.actions_queue.get_nowait()
        executor, = self.executors
        self.assertIsInstance(stop, StopExecutorAction)
        self.assertEqual(executor.config.id, stop.executor_id)
        self.dialect.only_accepts_cancels_of.add(oid)
        requests = []

        def request_cancel(connector_name, trading_pair, order_id):
            self.assertEqual((self.connector.name, self.PAIR, oid), (connector_name, trading_pair, order_id))
            requests.append(self.connector._execute_cancel(trading_pair, order_id))

        self.strategy.cancel = request_cancel
        executor.early_stop()
        with patch.object(executor, "_sleep", new_callable=AsyncMock):
            for t, count in ((0, 1), (5, 1), (59, 1), (60, 2)):
                self.strategy.current_timestamp = self.start_time + 1100 + t
                await executor.control_task()
                for request in requests:
                    await request
                requests.clear()
                self.assertEqual(count, len(self.stand_in.requests_for(self.dialect.CANCEL_PATH)))
        self.assert_book([(100, 1)], 101, 0)
        self.stand_in.end_order(oid, self.dialect.CANCELED)
        self.assertTrue(await self.read())
        self.assertEqual("cancelled", executor.get_custom_info()["order_end"])
        self.assert_book([], 101, 0)

    async def test_17_maximum_value_caps_the_first_and_only_order(self):
        self.dialect.instruments[0]["max_trade_amt"] = "1000"
        await self.connector._update_trading_rules()
        await self.ladder(quote=1515, buy_prices=[101, 100], buy_amounts_pct=[1, 1])
        action, = await self.cycle(0)
        await self.execute(action)
        self.assertEqual([], await self.cycle(61))
        self.assert_book([(100, 10)], 1515, 0)
        self.assertEqual(1, len(self.sent_orders()))

    async def test_outside_cancel_owes_the_level_immediately_after_a_confirmed_open(self):
        await self.ladder()
        first, = await self.cycle(0)
        oid = await self.execute(first)
        self.assertEqual([], await self.cycle(1))
        self.assertEqual(1, self.ctrl._pace["buy_100"].attempts)
        self.assertTrue(await self.read())
        self.assertEqual([], await self.cycle(2))
        self.assertEqual(0, self.ctrl._pace["buy_100"].attempts)
        self.stand_in.end_order(oid, self.dialect.CANCELED)
        self.assertTrue(await self.read())
        await self.connector._update_balances()
        retry, = await self.cycle(3)
        self.assertNotEqual(oid, await self.execute(retry))
        self.assertEqual([(0, "buy_100", 100, 1), (3, "buy_100", 100, 1)], self.history)
        self.assert_book([(100, 1)], 101, 0)

    async def test_an_hour_of_refusals_then_one_order(self):
        await self.ladder(executor_refresh_time=60)
        tries = [*range(0, 151, 15), 180, 240, 360, 600, 1080, 1980, 2880]
        for t in tries:
            if t:
                self.assertEqual([], await self.cycle(t - 1))
            self.refuse()
            action, = await self.cycle(t)
            await self.execute(action, OrderState.FAILED)
            await self.connector._update_balances()
        self.assertEqual([], await self.cycle(3600))
        self.assertEqual([], await self.cycle(3779))
        last, = await self.cycle(3780)
        await self.execute(last)
        self.assertEqual(len(tries) + 1, len(self.sent_orders()))
        self.assertEqual([(3780, "buy_100", 100, 1)], self.history)
        self.assert_book([(100, 1)], 101, 0)

    async def test_fault_free_event_ladder_matches_previous_orders_and_times(self):
        # The pre-change sequence for the same two equal-weight levels per side.
        # At t=10 the nearest buy fills. The sell refresh cancels both sells,
        # then uses the new inventory on the following tick. At t=40 the buy
        # cooldown lapses and the remaining quote is split over both buys.
        await self.ladder(quote=202, base=1, buy_prices=[100, 80], buy_amounts_pct=[1, 1],
                          sell_prices=[110, 120], sell_amounts_pct=[1, 1], buy_cooldown_time=30,
                          event_refresh_enabled=True, passive_order_placement=True,
                          cancel_disabled_side_orders=True, out_of_range_action="dormant")
        before = [
            (0, "buy_100", 100, 1), (0, "buy_80", 80, D("1.25")),
            (0, "sell_110", 110, D("0.5")), (0, "sell_120", 120, D("0.5")),
            (11, "sell_110", 110, 1), (11, "sell_120", 120, 1),
            (41, "buy_100", 100, D("0.5")), (41, "buy_80", 80, D("0.625")),
        ]
        for action in await self.cycle(0):
            await self.execute(action)
        self.assertEqual(before[:4], self.history)
        self.assertTrue(await self.read())
        self.assertEqual([], await self.cycle(1))
        oid = self.executors[0].get_custom_info()["order_id"]
        self.stand_in.fill(oid, 1, 100, 1)
        self.stand_in.set_balance("USD", 2899, 2798)
        self.stand_in.set_balance(self.coin, 4, 3)
        self.assertTrue(await self.read())
        self.assertEqual([], await self.cycle(10))  # the old balance cannot start a cancel wave
        await self.connector._update_balances()
        for t, indexes in ((10, [2, 3]), (40, [1])):
            if t == 40:
                self.assertEqual([], await self.cycle(39))
            stops = await self.cycle(t)
            self.assertEqual([self.executors[i].config.id for i in indexes], [a.executor_id for a in stops])
            for i in indexes:
                executor = self.executors[i]
                executor.early_stop()
                order_id = executor.get_custom_info()["order_id"]
                await self.connector._execute_cancel(self.PAIR, order_id)
                self.assertTrue(await self.read())
                self.assertEqual("cancelled", executor.get_custom_info()["order_end"])
            self.stand_in.set_balance(self.coin, 4, 4)
            self.stand_in.set_balance("USD", 2899, 2899 if t == 40 else 2798)
            await self.connector._update_balances()
            for action in await self.cycle(t + 1):
                await self.execute(action)
        self.assertEqual(before, self.history)
        self.assertEqual(len(before), len(self.sent_orders()))
        self.assert_book([(100, D("0.5")), (80, D("0.625")), (110, 1), (120, 1)], 101, 2)

    async def test_unknown_is_occupied_even_across_refreshes(self):
        await self.ladder(executor_refresh_time=60)
        self.stand_in.refuse_next(self.dialect.PLACE_PATH, 503, "server_error", is_carried_out=True)
        action, = await self.cycle(0)
        oid = await self.execute(action)
        self.assertEqual("UNKNOWN", self.connector.in_flight_orders[oid].exchange_order_id)
        for t in (15, 60, 120, 1200):
            self.assertEqual([], await self.cycle(t))
        self.assertEqual(1, self.ctrl._pace["buy_100"].attempts)
        self.assertEqual(1, len(self.sent_orders()))
        self.assert_book([(100, 1)], 101, 0)


class _NonkycRun(_LadderRun):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.market = self.nonkyc_market()
        self.start_recorder(self.market)
        # Booking and the following HTTP request can share a coarse Windows
        # clock tick. Give both components the same high-resolution wall clock.
        epoch = time.time() - time.perf_counter()
        wall = self.enterContext(patch("range_inventory_ladder.time", wraps=time))
        wall.time.side_effect = lambda: epoch + time.perf_counter()
        self.enterContext(patch("hummingbot.connector.exchange.nonkyc.nonkyc_exchange.time", wall))
        # The loopback NonKYC exchange has orders and trades. Add the balance
        # snapshot requested after cancels, with the holds of its active orders.
        carry_out = self.nonkyc._carry_out

        def with_balances(path, parameters, body):
            if path != nonkyc_constants.USER_BALANCES_PATH_URL:
                return carry_out(path, parameters, body)
            return 200, self.wallet_rows()

        self.patch(self.nonkyc, "_carry_out", with_balances)
        # Run a day on the strategy clock, with a live user stream and the
        # connector's normal long polling interval. Only the HTTP throttler's
        # windows use the much shorter real elapsed time of the test.
        for limit in self.market._throttler._rate_limits:
            self.patch(limit, "time_interval", 0.05)
        self.patch(type(self.market._user_stream_tracker), "last_recv_time",
                   property(lambda tracker: self.market.current_timestamp))
        self.polls = []
        await self.bid(101)
        await self.poll_if_due(0)

    def wallet_rows(self):
        quote, base = D(1000), D(10)
        held_quote = held_base = D(0)
        for order in list(self.nonkyc.orders.values()):
            # Only buys fill in this replay.
            for trade in order["trades"]:
                base += D(trade["quantity"])
                quote -= D(trade["totalWithFee"])
            if order["isActive"]:
                remaining = D(self.nonkyc._with_amounts(order)["remainQuantity"])
                if order["side"] == "buy":
                    held_quote += remaining * D(order["price"]) * D("1.002")
                else:
                    held_base += remaining
        return [
            {"asset": "USDT", "available": str(quote - held_quote), "held": str(held_quote)},
            {"asset": "XMR", "available": str(base - held_base), "held": str(held_base)},
        ]

    async def poll_if_due(self, t):
        timestamp = self.now + t
        self.market._set_current_timestamp(timestamp)
        self.market.tick(timestamp)
        if self.market._poll_notifier.is_set():
            # Drive the balance leg of ExchangePyBase's polling loop. Order
            # changes are delivered separately through real per-order reads.
            self.market._poll_notifier.clear()
            self.polls.append(t)
            await self.market._update_all_balances()
            self.assertIsNotNone(self.market.balance_generation("XMR"))
            self.assertIsNotNone(self.market.balance_generation("USDT"))

    async def push_balances(self, *assets):
        async def messages():
            for row in self.wallet_rows():
                if row["asset"] in assets:
                    yield {"method": "balanceUpdate", "params": {
                        "ticker": row["asset"], "available": row["available"], "held": row["held"]}}

        with patch.object(self.market, "_iter_user_event_queue", messages):
            await self.market._user_stream_event_listener()
        for asset in assets:
            self.assertIsNone(self.market.balance_generation(asset))

    def balance_requests(self):
        return sum(path == nonkyc_constants.USER_BALANCES_PATH_URL for _, path, _, _ in self.nonkyc.requests)

    async def bid(self, price):
        self.nonkyc.prices.update(bids=D(price), asks=D(102))
        tracker = self.market.order_book_tracker
        tracker._order_books[self.NONKYC_PAIR] = await self.market._orderbook_ds.get_new_order_book(self.NONKYC_PAIR)
        tracker._order_books_initialized.set()

    async def tick_ladder(self, t):
        await self.poll_if_due(t)
        actions = await self.cycle(t)
        for action in actions:
            if isinstance(action, StopExecutorAction):
                executor = next(e for e in self.executors if e.config.id == action.executor_id)
                oid = executor.get_custom_info()["order_id"]
                executor.early_stop()
                await self.market._execute_cancel(self.NONKYC_PAIR, oid)
                await self.until(lambda: executor.is_closed)
                self.assertEqual("cancelled", executor.get_custom_info()["order_end"])
                self.history.append((t, "cancel", executor.config.price, executor.config.amount))
                await self.push_balances("USDT" if executor.config.side == TradeType.BUY else "XMR")
            else:
                executor = await self.send(action)
                oid = executor.get_custom_info()["order_id"]
                self.assertTrue(oid)
                await self.until(lambda: oid in self.market.in_flight_orders
                                 and not self.market.in_flight_orders[oid].is_pending_create)
                order = self.nonkyc.orders[self.market.in_flight_orders[oid].exchange_order_id]
                self.assertTrue(order["isActive"])
                self.history.append((t, order["side"], D(order["price"]), D(order["quantity"])))

    async def read_order(self, order):
        tracked = self.market.in_flight_orders[order["userProvidedId"]]
        update = await self.market._request_order_status(tracked)
        await self.market._order_tracker.process_order_update(update)
        await self.push_balances("USDT", "XMR")

    def assert_resting(self, expected):
        resting = [o for o in self.nonkyc.orders.values() if o["isActive"]]
        self.assertEqual(sorted(expected), sorted((o["side"], D(o["price"]), D(o["quantity"])) for o in resting))
        self.assertEqual({o["userProvidedId"] for o in resting}, set(self.market.in_flight_orders))


class TestNonkycPlan(_NonkycRun, FileBooks):
    async def test_creation_quantity_alone_does_not_reset_pace_after_outside_cancel(self):
        self.start_ladder(self.market, self.NONKYC_PAIR, 101, 0)
        self.nonkyc.change_next_answer(nonkyc_constants.CREATE_ORDER_PATH_URL, status="New")
        await self.tick_ladder(0)
        order, = self.nonkyc.orders.values()
        oid = order["userProvidedId"]
        self.assertEqual(OrderState.OPEN, self.market.in_flight_orders[oid].current_state)
        self.assertEqual(0, self.market._reported_executions[oid])
        await self.tick_ladder(1)
        pace = self.ctrl._pace["buy_100"]
        self.assertEqual((1, self.start_time + 15), (pace.attempts, pace.next_try))
        order.update(isActive=False, status="Cancelled")
        await self.read_order(order)
        for t in (2, 14):
            await self.tick_ladder(t)
            self.assert_resting([])
        await self.tick_ladder(15)
        self.assertEqual([(0, "buy", 100, 1), (15, "buy", 100, 1)], self.history)
        self.assertEqual((2, self.start_time + 30), (pace.attempts, pace.next_try))
        self.assert_resting([("buy", 100, 1)])

    async def test_outside_cancel_before_the_stop_reaches_nonkyc_keeps_the_delay(self):
        self.start_ladder(self.market, self.NONKYC_PAIR, 101, 0, executor_refresh_time=5)
        await self.tick_ladder(0)
        self.ctrl.config.enable_buys = False
        stop, = await self.cycle(1)
        self.assertEqual(self.executors[0].config.id, stop.executor_id)
        order, = self.nonkyc.orders.values()
        order.update(isActive=False, status="Cancelled")
        await self.read_order(order)
        self.ctrl.config.enable_buys = True
        for t in (2, 5, 10, 14):
            await self.tick_ladder(t)
            self.assert_resting([])
        await self.tick_ladder(15)
        self.assertEqual([(0, "buy", 100, 1), (15, "buy", 100, 1)], self.history)
        self.assert_resting([("buy", 100, 1)])

    async def test_fault_free_nonkyc_refreshes_then_partial_and_full_fill(self):
        self.start_ladder(self.market, self.NONKYC_PAIR, D("200.4"), 0,
                          buy_prices=[100, 80], buy_amounts_pct=[1, 1],
                          sell_prices=[110, 120], sell_amounts_pct=[1, 1],
                          executor_refresh_time=20, buy_cooldown_time=8, fee_rate=D("0.002"))
        # Independent reference for the previous event policy. The bid alternates
        # between 101 and 100. Each timer cancels the old book, then the next
        # tick divides 200 of principal equally over the passive prices.
        both = [("buy", 100, 1), ("buy", 80, D("1.25"))]
        far = [("buy", 80, D("2.5"))]
        before = [(0, *order) for order in both]
        for t in range(20, 401, 20):
            old, new = (both, far) if t % 40 else (far, both)
            before.extend((t, "cancel", price, amount) for _, price, amount in old)
            before.extend((t + 1, *order) for order in new)
        # 0.08 cannot fund two sells of at least 5 each. Completing the buy
        # funds both sells and leaves 100 of principal for the cooldown rebuild.
        before.extend([
            (405, "sell", 110, D("0.08")), (410, "cancel", 110, D("0.08")),
            (411, "sell", 110, D("0.5")), (411, "sell", 120, D("0.5")),
            (418, "cancel", 80, D("1.25")),
            (419, "buy", 100, D("0.5")), (419, "buy", 80, D("0.625")),
        ])
        for t in range(420):
            if 0 < t <= 400 and t % 20 == 0:
                await self.bid(100 if t % 40 else 101)
            if t in (405, 410):
                order, = (o for o in self.nonkyc.orders.values() if o["isActive"] and D(o["price"]) == 100)
                quantity = D("0.08") if t == 405 else D("0.92")
                self.nonkyc.add_trade(order, quantity, self.nonkyc._now_ms())
                trade = order["trades"][-1]
                trade["totalWithFee"] = str(quantity * 100 + D(trade["fee"]))
                order.update(isActive=t == 405, status="Partly Filled" if t == 405 else "Filled")
                await self.read_order(order)
            await self.tick_ladder(t)
            if t in (405, 410, 411):
                self.assertNotIn(t, self.polls)
                if t == 410:
                    self.assertIsNone(self.market.balance_generation("XMR"))
                else:
                    self.assertGreater(self.market.balance_generation("XMR"), self.ctrl._last_fill_wall)
            if t <= 401 and t % 20 == 1:
                self.assert_resting(far if t % 40 == 21 else both)
        self.assertEqual(before, self.history)
        self.assertEqual([(side, price, amount) for _, side, price, amount in before if side != "cancel"],
                         [(b["side"], D(b["price"]), D(b["quantity"]))
                          for b in self.nonkyc.bodies(nonkyc_constants.CREATE_ORDER_PATH_URL)])
        self.assertEqual((D("100.2"), 1), (D(self.ctrl._state["owned_quote"]), D(self.ctrl._state["owned_base"])))
        self.assert_resting([("buy", 100, D("0.5")), ("buy", 80, D("0.625")),
                             ("sell", 110, D("0.5")), ("sell", 120, D("0.5"))])


class TestPlan(H._Harness):
    def funded(self, quote=202, base=0, **settings):
        balances = {"XMR": [D(base), D(base)], "USDT": [D(quote), D(quote)]}
        md = H._make_mdp(balances=balances, mid=105, bid=104, ask=106)
        options = dict(buy_prices=[100, 80], buy_amounts_pct=[1, 1], sell_prices=[110, 120],
                       sell_amounts_pct=[1, 1], fee_rate=D("0.01"))
        options.update(settings)
        ctrl = self._build(md, **options)
        self._init_state(ctrl, owned_quote=quote, owned_base=base, seed_value=quote + base * D(105))
        return ctrl, md

    def test_twenty_refreshes_without_an_open_report_record(self):
        ctrl, md = self.funded(connector_name="kraken", executor_refresh_time=10)
        connector = md.get_connector.return_value
        del connector._looked_up_orders, connector._shown_orders, connector._reported_executions
        bid = 104
        md.get_price_by_type.side_effect = lambda c, p, kind: D(bid if kind == PriceType.BestBid else 105)
        for wave in range(21):
            now = 1000 + 10 * wave
            if wave:
                bid = 100 if wave % 2 else 104
                stops = self._full(ctrl, md, now)
                self.assertEqual([e.id for e in ctrl.executors_info], [s.executor_id for s in stops])
                H._terminate(ctrl.executors_info, now)
                for executor in ctrl.executors_info:
                    executor.custom_info["order_end"] = "cancelled"
            sent_at = now + int(wave > 0)
            actions = self._full(ctrl, md, sent_at)
            expected = [(80, D("2.5"))] if wave % 2 else [(100, 1), (80, D("1.25"))]
            self.assertEqual(expected, [(a.executor_config.price, a.executor_config.amount) for a in actions])
            resting = H._materialize(actions)
            for executor, action in zip(resting, actions):
                cfg = action.executor_config
                self.assertTrue(ctrl.may_send_order(cfg))
                executor.id = cfg.id
                executor.connector_name = cfg.connector_name
                executor.custom_info.update(order_id=cfg.id, order_was_sent=True)
            ctrl.executors_info = resting
            self.assertEqual([], self._full(ctrl, md, sent_at + 1))
            pace = ctrl._pace["buy_80"]
            self.assertEqual((1, sent_at + 15), (pace.attempts, pace.next_try))

    def test_hard_pause_allows_session_end_and_pending_rebuild_stops(self):
        ctrl, md = self.funded(cancel_orders_on_market_data_hard_pause=False, cancel_orders_on_session_end=True)
        ctrl.executors_info = H._materialize(self._full(ctrl, md, 1000))
        md.get_price_by_type.side_effect = ValueError("no price")
        self.assertEqual([], self._full(ctrl, md, 1001))
        self.assertEqual([], self._full(ctrl, md, 1901))
        self.assertTrue(ctrl._market_data_hard_pause)
        for reason in ("_session_expired", "_config_rebuild_pending"):
            with patch.object(ctrl, reason, True):
                self.assertEqual(["m0", "m1"], [a.executor_id for a in ctrl.determine_executor_actions()])

    def test_last_look_honors_a_pause_and_a_lower_quota(self):
        ctrl, md = self.funded()
        near, far = self._full(ctrl, md, 1000)
        ctrl.config.manual_kill_switch = True
        self.assertFalse(ctrl.may_send_order(near.executor_config))
        ctrl.config.manual_kill_switch = False
        ctrl.config.shared_account_quote_quota = D("80.80")
        self.assertFalse(ctrl.may_send_order(far.executor_config))
        self.assertEqual([0, 0], [ctrl._pace[level].attempts for level in ("buy_100", "buy_80")])
        actions = self._full(ctrl, md, 1001)
        self.assertEqual([(100, D("0.4")), (80, D("0.5"))],
                         [(a.executor_config.price, a.executor_config.amount) for a in actions])
        self.assertTrue(all(ctrl.may_send_order(a.executor_config) for a in actions))

    def test_only_one_of_two_identical_proposals_can_leave_in_the_second_cycle(self):
        ctrl, md = self.funded()
        first, _ = self._full(ctrl, md, 1000)
        deferred, _ = self._full(ctrl, md, 1001)
        self.assertTrue(ctrl.may_send_order(first.executor_config))
        self.assertFalse(ctrl.may_send_order(deferred.executor_config))
        self.assertEqual(1, ctrl._pace["buy_100"].attempts)
        self.assertEqual([], self._full(ctrl, md, 1016))

    def test_deferred_orders_cannot_spend_another_ladders_money_after_compression(self):
        ctrl, md = self.funded()
        near, far = self._full(ctrl, md, 1000)
        # The wallet still holds 202, but this ladder can now fund just one rung.
        ctrl._state["owned_quote"] = "8.08"
        current, = self._full(ctrl, md, 1001)
        self.assertFalse(ctrl.may_send_order(far.executor_config))
        self.assertFalse(ctrl.may_send_order(near.executor_config))
        self.assertEqual([0, 0], [ctrl._pace[level].attempts for level in ("buy_100", "buy_80")])
        cfg = current.executor_config
        self.assertEqual(("buy_100", D(100), D("0.08")), (cfg.level_id, cfg.price, cfg.amount))
        self.assertTrue(ctrl.may_send_order(cfg))

    def test_deferred_capped_order_still_needs_its_share_free(self):
        ctrl, md = self.funded()
        md.get_connector.return_value.trading_rules = {
            "XMR-USDT": SimpleNamespace(max_order_size=D("0.75"))}
        near, far = self._full(ctrl, md, 1000)
        ctrl.executors_info = H._materialize([near])
        # The resting buy takes 75.75. The capped far buy still costs 60.60
        # in the full plan, but the purse now has only 45.45 free.
        ctrl._state["owned_quote"] = "121.20"
        self.assertEqual([], self._full(ctrl, md, 1001))
        self.assertEqual(D("45.45"), ctrl.processed_data["owned_quote_free"])
        self.assertEqual(D("0.75"), ctrl._plan_buy_book()["buy_80"])
        self.assertFalse(ctrl.may_send_order(far.executor_config))
        self.assertEqual(0, ctrl._pace["buy_80"].attempts)
        ctrl._state["owned_quote"] = "136.35"
        fresh, = self._full(ctrl, md, 1002)
        cfg = fresh.executor_config
        self.assertEqual((D(80), D("0.75")), (cfg.price, cfg.amount))
        self.assertTrue(ctrl.may_send_order(cfg))

    def test_last_look_counts_an_unsent_executor_reservation_once(self):
        for owned, allowed in (("202", True), ("121.20", False)):
            with self.subTest(owned=owned):
                ctrl, md = self.funded()
                md.get_connector.return_value.trading_rules = {
                    "XMR-USDT": SimpleNamespace(max_order_size=D("0.75"))}
                near, far = self._full(ctrl, md, 1000)
                ctrl.executors_info = H._materialize([near, far])
                ctrl.executors_info[-1].id = far.executor_config.id
                ctrl._state["owned_quote"] = owned
                self.assertEqual([], self._full(ctrl, md, 1001))
                self.assertEqual(D("136.35"), ctrl.processed_data["active_buy_reserved_quote"])
                self.assertEqual(allowed, ctrl.may_send_order(far.executor_config))
                self.assertEqual(int(allowed), ctrl._pace["buy_80"].attempts)

    def test_disabled_side_and_two_cycles_void_the_proposal_without_an_attempt(self):
        ctrl, md = self.funded()
        first, second = self._full(ctrl, md, 1000)
        ctrl.config.enable_buys = False
        self.assertFalse(ctrl.may_send_order(first.executor_config))
        ctrl.config.enable_buys = True
        for t in (1001, 1002):
            md.time.return_value = t
            asyncio.run(ctrl.update_processed_data())
        self.assertFalse(ctrl.may_send_order(second.executor_config))
        self.assertEqual([0, 0], [ctrl._pace[level].attempts for level in ("buy_100", "buy_80")])
        self.assertEqual([(100, 1), (80, D("1.25"))],
                         [(a.executor_config.price, a.executor_config.amount) for a in ctrl.determine_executor_actions()])

    def test_only_missing_share_is_issued_at_the_current_size(self):
        ctrl, md = self.funded()
        first, second = self._full(ctrl, md, 1000)
        ctrl.on_budget_preflight_result(second, "dropped")
        ctrl.executors_info = H._materialize([first])
        ctrl._state["owned_quote"] = "404"
        md.get_balance.side_effect = lambda c, asset: D(404 if asset == "USDT" else 0)
        md.get_available_balance.side_effect = lambda c, asset: D(303 if asset == "USDT" else 0)
        self.assertEqual([], self._full(ctrl, md, 1014))
        missing, = self._full(ctrl, md, 1015)
        self.assertEqual((80, D("2.5")), (missing.executor_config.price, missing.executor_config.amount))
        self.assertEqual({"buy_100": D(2), "buy_80": D("2.5")}, ctrl._plan_buy_book())

    def test_rounded_overlap_removed_and_merged_weight_survives_compression(self):
        ctrl, md = self.funded(quote=0, base=3, passive_order_placement=False,
                               buy_prices=[D("100.001")], buy_amounts_pct=[1],
                               sell_prices=[D("100.009"), D("110.011"), D("110.019"), D(120)],
                               sell_amounts_pct=[5, 1, 1, 1])
        md.quantize_order_price.side_effect = lambda c, p, price: price // D("0.01") * D("0.01")
        with patch.object(ctrl.logger(), "warning") as warnings:
            actions = self._full(ctrl, md, 1000)
            self.assertEqual([("sell_110.011", D("110.01"), D(2)), ("sell_120", D(120), D(1))],
                             [(a.executor_config.level_id, a.executor_config.price, a.executor_config.amount)
                              for a in actions])
            self._full(ctrl, md, 1001)
            self.assertEqual(1, sum("merging sell" in c.args[0] for c in warnings.call_args_list))

    def test_exit_waits_for_ordinary_ends_and_ordinary_orders_wait_for_exit(self):
        ctrl, md = self.funded(quote=0, base=2, out_of_range_action="market_exit",
                               regime_dwell_seconds=0)
        ordinary = self._full(ctrl, md, 1000)
        ctrl.executors_info = H._materialize(ordinary)
        self.assertEqual(2, len(ordinary))
        md.get_price_by_type.side_effect = lambda c, p, kind: D(130)
        self.assertEqual({"m0", "m1"}, {a.executor_id for a in self._full(ctrl, md, 1001)})
        for e in ctrl.executors_info:
            e.status, e.is_active = RunnableStatus.SHUTTING_DOWN, False
        self.assertEqual([], self._full(ctrl, md, 1002))
        self.assertEqual(0, ctrl.processed_data["deployable_base_total"])
        H._terminate(ctrl.executors_info, 1003)
        exit_action, = self._full(ctrl, md, 1004)
        cfg = exit_action.executor_config
        self.assertEqual(("sell_oob", 120, 2, ExecutionStrategy.LIMIT, True),
                         (cfg.level_id, cfg.price, cfg.amount, cfg.execution_strategy, cfg.single_order))
        ctrl.executors_info = H._materialize([exit_action], "exit")
        ctrl.config.enable_sells = False
        ctrl.config.cancel_disabled_side_orders = False
        md.get_price_by_type.side_effect = lambda c, p, kind: D(105)
        self.assertEqual([], self._full(ctrl, md, 1005))
        ctrl.config.enable_sells = True
        stop, = self._full(ctrl, md, 1006)
        self.assertEqual("exit0", stop.executor_id)
        H._terminate(ctrl.executors_info, 1007)
        self.assertEqual([(110, 1), (120, 1)],
                         [(a.executor_config.price, a.executor_config.amount)
                          for a in self._full(ctrl, md, 1008)])

    def test_exit_and_ordinary_orders_have_independent_pace_and_the_same_caps(self):
        ctrl, md = self.funded(quote=0, base=2, out_of_range_action="market_exit",
                               regime_dwell_seconds=0)
        md.get_connector.return_value.trading_rules = {
            "XMR-USDT": SimpleNamespace(max_order_size=D("0.75"), max_order_value=D(84))}
        md.get_price_by_type.side_effect = lambda c, p, kind: D(130)
        action, = self._full(ctrl, md, 1000)
        self.assertEqual((120, D("0.7")), (action.executor_config.price, action.executor_config.amount))
        ctrl.on_budget_preflight_result(action, "dropped")
        self.assertEqual([], self._full(ctrl, md, 1001))
        md.get_price_by_type.side_effect = lambda c, p, kind: D(105)
        actions = self._full(ctrl, md, 1002)
        self.assertEqual([(110, D("0.75")), (120, D("0.7"))],
                         [(a.executor_config.price, a.executor_config.amount) for a in actions])
        md.get_price_by_type.side_effect = lambda c, p, kind: D(130)
        self.assertFalse(ctrl.may_send_order(actions[0].executor_config))
        self.assertEqual([], self._full(ctrl, md, 1014))
        retry, = self._full(ctrl, md, 1015)
        self.assertEqual(("sell_oob", 120, D("0.7")),
                         (retry.executor_config.level_id, retry.executor_config.price, retry.executor_config.amount))

    def test_changed_tick_or_cap_vetoes_without_consuming_the_retry_delay(self):
        ctrl, md = self.funded()
        first, second = self._full(ctrl, md, 1000)
        md.quantize_order_price.side_effect = lambda c, pair, price: price // 3 * 3
        self.assertFalse(ctrl.may_send_order(first.executor_config))
        md.quantize_order_price.side_effect = lambda c, pair, price: price
        md.get_connector.return_value.trading_rules = {"XMR-USDT": SimpleNamespace(max_order_size=D("0.75"))}
        self.assertFalse(ctrl.may_send_order(second.executor_config))
        self.assertEqual([(100, D("0.75")), (80, D("0.75"))],
                         [(a.executor_config.price, a.executor_config.amount)
                          for a in self._full(ctrl, md, 1001)])
        self.assertEqual([0, 0], [ctrl._pace[level].attempts for level in ("buy_100", "buy_80")])
