import asyncio
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock

from aiohttp import ClientSession
from yarl import URL
from test.hummingbot.connector.exchange.webull.test_webull_orders import WebullOrdersTestCase
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PolledStandIn, StandInRequest
from test.hummingbot.strategy_v2.controllers import test_range_inventory_ladder_preflight_retry as H
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.network_iterator import NetworkStatus
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.strategy_v2.executors.order_executor.order_executor import OrderExecutor


class TestRulesOutage(WebullOrdersTestCase):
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

    async def test_rule_loss_skips_the_outage_timer(self):
        await asyncio.wait_for(self.exercise(), 4)

    async def exercise(self):
        x, s = self.connector, self.stand_in
        s.set_balance('BTC', 0, 0)
        s.set_quote(self.PAIR, 101, 102)
        await self.update_quotes([self.PAIR])
        await x._status_polling_loop_fetch_updates()
        ds = x._orderbook_ds
        ds._output = asyncio.Queue()
        for pair in x.trading_pairs:
            x.order_book_tracker._order_books[pair] = await ds.get_new_order_book(pair)
        x.order_book_tracker._order_books_initialized.set()
        ds.update_books()
        book = x.order_book_tracker.order_books[self.PAIR]
        self.assertTrue(list(book.bid_entries()))
        md = MarketDataProvider({x.name: x})
        md.time = lambda: self.now
        self.assertTrue(md.ready)
        h = H._Harness()
        h.setUp()
        self.addCleanup(h.doCleanups)
        c = h._build(md, connector_name=x.name, trading_pair=self.PAIR,
                     total_amount_quote=D('101'), fee_rate=D('0.01'),
                     buy_prices=[100], buy_amounts_pct=[1],
                     sell_prices=[110], sell_amounts_pct=[1])
        c.actions_queue = asyncio.Queue()
        self.assertEqual(900, c.config.max_market_data_unavailable_seconds)
        self.assertTrue(c.config.cancel_orders_on_market_data_hard_pause)
        self.assertEqual(1800, x.TRADING_RULES_INTERVAL)
        c.executors_update_event.set()
        await c.control_task()
        [action] = c.actions_queue.get_nowait()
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
        c.executors_info = [e.executor_info]
        c.executors_update_event.set()
        await x._status_polling_loop_fetch_updates()
        await c.control_task()
        self.assertTrue(c.actions_queue.empty())
        before = c._cycles_seen
        original = self.dialect.instruments
        self.dialect.instruments = [dict(row, status='CO') for row in original]
        await x._update_trading_rules()
        self.assertEqual({}, x.trading_rules)
        self.assertFalse(x.status_dict['trading_rule_initialized'])
        self.assertEqual([], list(book.bid_entries()))
        self.assertEqual([], list(book.ask_entries()))
        self.assertFalse(md.ready)
        start = self.now
        for elapsed in (0, 1, 899, 901, 1200, 1799):
            self.now = start + elapsed
            x._set_current_timestamp(self.now)
            self.assertEqual(NetworkStatus.CONNECTED, await x.check_network())
            await x._status_polling_loop_fetch_updates()
            self.assertFalse(x.is_balance_settling)
            self.assertTrue(x.status_dict['account_balance'])
            self.assertFalse(md.ready)
            c.executors_update_event.set()
            await c.control_task()
            self.assertEqual(before, c._cycles_seen)
            self.assertIsNone(c._market_data_unavailable_since)
            self.assertFalse(c._market_data_hard_pause)
            self.assertTrue(c.actions_queue.empty())
            self.assertIn(oid, x.in_flight_orders)
        self.now = start + x.TRADING_RULES_INTERVAL
        self.dialect.instruments = original
        await x._update_trading_rules()
        await self.update_quotes([self.PAIR, self.OTHER_PAIR])
        ds.update_books()
        self.assertTrue(md.ready)
        self.assertTrue(list(book.ask_entries()))
        c.executors_update_event.set()
        await c.control_task()
        self.assertGreater(c._cycles_seen, before)
        self.assertTrue(c.processed_data['market_data_ready'])
        self.assertTrue(c.actions_queue.empty())
        self.assertEqual(0, self.number_of_requests(self.dialect.CANCEL_PATH))
        self.assertEqual(OrderState.OPEN, order.current_state)
        self.assertFalse(s.orders[oid].is_ended)
