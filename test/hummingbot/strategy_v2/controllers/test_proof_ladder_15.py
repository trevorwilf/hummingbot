import asyncio
import time
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock, Mock

from aiohttp import ClientSession
from yarl import URL
from test.hummingbot.connector.exchange.webull.test_webull_orders import WebullOrdersTestCase
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PolledStandIn, StandInRequest
from test.hummingbot.strategy_v2.controllers import test_range_inventory_ladder_preflight_retry as H
from hummingbot.connector.utilities.polled_exchange import polled_constants, polled_exchange_base
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.strategy_v2.executors.order_executor.order_executor import OrderExecutor


class TestBetweenPolls(WebullOrdersTestCase):
    def reply(self, method, url, params=None, data=None, headers=None, **kwargs):
        u = URL(url)
        if params:
            u = u.update_query(params)
        req = StandInRequest(method, u.path, headers or {}, (data or '').encode(), u.raw_path_qs)
        self.stand_in.requests.append(req)
        status, body = self.dialect.answer(self.stand_in, req)
        return MagicMock(status=status, method=method, url=u, content_type='application/json',
                         json=AsyncMock(return_value=body))

    async def asyncSetUp(self):
        self.patch(PolledStandIn, 'start', return_value=None)
        self.patch(ClientSession, 'request', new=AsyncMock(side_effect=self.reply))
        await asyncio.wait_for(super().asyncSetUp(), 4)

    async def test_sell_refresh_is_consumed_before_balance_arrives(self):
        await asyncio.wait_for(self.exercise(), 4)

    async def exercise(self):
        x, s = self.connector, self.stand_in
        s.set_quote(self.PAIR, 101, 102)
        s.set_balance('BTC', 0, 0)
        await self.update_quotes([self.PAIR])
        await x._status_polling_loop_fetch_updates()
        ds = x._orderbook_ds
        ds._output = asyncio.Queue()
        for pair in x.trading_pairs:
            x.order_book_tracker._order_books[pair] = await ds.get_new_order_book(pair)
        x.order_book_tracker._order_books_initialized.set()
        md = MarketDataProvider({x.name: x})
        md.time = lambda: self.now
        h = H._Harness()
        h.setUp()
        self.addCleanup(h.doCleanups)
        c = h._build(md, connector_name=x.name, trading_pair=self.PAIR,
                     total_amount_quote=D('101'), fee_rate=D('0.01'),
                     buy_prices=[100], buy_amounts_pct=[1],
                     sell_prices=[110], sell_amounts_pct=[1])
        self.assertEqual(60, c.config.empty_side_watchdog_seconds)
        await c.update_processed_data()
        [action] = c.determine_executor_actions()
        self.assertEqual(D('1'), action.executor_config.amount)
        strategy = MagicMock()
        strategy.connectors = md.connectors
        strategy.market_data_provider = md
        strategy.current_timestamp = self.now
        strategy.buy.side_effect = lambda name, pair, amount, kind, price, position: x.buy(pair, amount, kind, price)
        e = OrderExecutor(strategy, action.executor_config, update_interval=0)
        e._status = H.RunnableStatus.RUNNING
        e.register_events()
        await e.control_task()
        oid = e._order.order_id
        order = await self.outcome_of(oid)
        self.assertEqual(OrderState.OPEN, order.current_state)
        start = self.now
        origin = time.monotonic()
        clock = Mock(wraps=time)
        clock.monotonic.side_effect = lambda: origin + (self.now - start)
        self.patch(polled_exchange_base, 'time', clock)
        x.BALANCE_POLL_INTERVAL = polled_constants.BALANCE_POLL_INTERVAL
        self.assertEqual(30, x.BALANCE_POLL_INTERVAL)
        self.assertEqual(5, x.ORDER_POLL_INTERVAL)
        s.set_balance('USD', 100000, 99899)
        await x._status_polling_loop_fetch_updates()
        self.assertNotIn(oid, x._holds)
        self.assertEqual(D('0'), x.get_available_balance('BTC'))
        c.executors_info = [e.executor_info]
        await c.update_processed_data()
        self.assertEqual([], c.determine_executor_actions())
        self.assertFalse(c._sell_side_dirty)
        reads = self.number_of_requests(self.dialect.POSITIONS_PATH)
        s.fill(oid, '1', '100', '1')
        s.set_balance('BTC', 1, 1)
        s.set_balance('USD', 99899, 99899)
        self.now = start + 5
        strategy.current_timestamp = self.now
        x._set_current_timestamp(self.now)
        await x._status_polling_loop_fetch_updates()
        self.assertEqual(OrderState.FILLED, order.current_state)
        self.assertEqual(reads, self.number_of_requests(self.dialect.POSITIONS_PATH))
        self.assertFalse(x.is_balance_settling)
        self.assertEqual(D('0'), x.get_available_balance('BTC'))
        c.executors_info = [e.executor_info]
        await c.update_processed_data()
        self.assertEqual(D('1'), D(c._state['owned_base']))
        self.assertTrue(c._sell_side_dirty)
        self.assertEqual('buy_fill', c._sell_dirty_reason)
        self.assertEqual({}, c._plan_sell_book())
        self.assertEqual({}, c._resting_side_book(TradeType.SELL))
        self.assertEqual([], c.determine_executor_actions())
        self.assertFalse(c._sell_side_dirty)
        for elapsed in (30, 89, 90):
            self.now = start + elapsed
            x._set_current_timestamp(self.now)
            await x._status_polling_loop_fetch_updates()
            self.assertGreater(x.get_available_balance('BTC'), D('0'))
            self.assertFalse(x.is_balance_settling)
            await c.update_processed_data()
            self.assertTrue(c._plan_sell_book())
            if elapsed < 90:
                self.assertEqual(start + 30, c._side_empty_since['sell'])
                self.assertFalse(c._sell_side_dirty)
                self.assertEqual([], c.determine_executor_actions())
            else:
                self.assertEqual('empty_side_watchdog', c._sell_dirty_reason)
                [sell] = c.determine_executor_actions()
                self.assertEqual(TradeType.SELL, sell.executor_config.side)
                self.assertGreater(sell.executor_config.amount, D('0'))
