import asyncio
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock

from aiohttp import ClientSession
from yarl import URL
from test.hummingbot.connector.exchange.webull.test_webull_orders import WebullOrdersTestCase
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PolledStandIn, StandInRequest
from test.hummingbot.strategy_v2.controllers import test_range_inventory_ladder_preflight_retry as H
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.strategy_v2.executors.order_executor.order_executor import OrderExecutor
from hummingbot.strategy_v2.models.executors import CloseType


class TestMaximum(WebullOrdersTestCase):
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

    async def test_oversize_retries_and_watchdog_reproposal(self):
        await asyncio.wait_for(self.exercise(), 4)

    async def exercise(self):
        x, s = self.connector, self.stand_in
        self.dialect.instruments[0]['max_trade_amt'] = '1000'
        s.set_balance('BTC', 0, 0)
        s.set_quote(self.PAIR, 101, 102)
        await self.read_everything()
        await x._status_polling_loop_fetch_updates()
        ds = x._orderbook_ds
        ds._output = asyncio.Queue()
        for pair in x.trading_pairs:
            x.order_book_tracker._order_books[pair] = await ds.get_new_order_book(pair)
        x.order_book_tracker._order_books_initialized.set()
        md = MarketDataProvider({x.name: x})
        md.time = lambda: self.now
        self.assertTrue(md.ready)
        self.assertEqual(D('1000'), x.trading_rules[self.PAIR].max_order_value)
        h = H._Harness()
        h.setUp()
        self.addCleanup(h.doCleanups)
        c = h._build(md, connector_name=x.name, trading_pair=self.PAIR,
                     total_amount_quote=D('1515'), fee_rate=D('0.01'),
                     buy_prices=[101, 100], buy_amounts_pct=[1, 1],
                     sell_prices=[110], sell_amounts_pct=[1])
        await c.update_processed_data()
        self.assertEqual(D('101'), c.processed_data['best_bid'])
        self.assertEqual(D('1500'), c.processed_data['free_buy_budget_quote'])
        [first] = c.determine_executor_actions()
        cfg = first.executor_config
        self.assertEqual(('buy_100', D('100'), D('15')), (cfg.level_id, cfg.price, cfg.amount))
        self.assertGreater(cfg.price * cfg.amount, x.trading_rules[self.PAIR].max_order_value)
        self.assertEqual({'buy_100': D('15')}, c._refresh_wave['buy']['intended'])
        strategy = MagicMock()
        strategy.connectors = md.connectors
        strategy.market_data_provider = md
        strategy.current_timestamp = self.now
        strategy.buy.side_effect = lambda name, pair, amount, kind, price, position: x.buy(pair, amount, kind, price)
        e = OrderExecutor(strategy, cfg, update_interval=0, max_retries=1)
        e._status = H.RunnableStatus.RUNNING
        e.register_events()
        await e.validate_sufficient_balance()
        self.assertEqual(H.RunnableStatus.RUNNING, e.status)
        ids = []
        for attempt in (1, 2):
            strategy.current_timestamp += 1
            await e.control_task()
            oid = e._order.order_id
            ids.append(oid)
            order = await self.outcome_of(oid)
            self.assertEqual(OrderState.FAILED, order.current_state)
            self.assertEqual(D('1500'), order.amount * order.price)
            kind, message = self.failure_of(oid)
            self.assertEqual('OrderNotSentError', kind)
            self.assertIn('higher than the maximum value 1000', message)
            self.assertEqual(attempt, e.get_custom_info()['current_retries'])
            self.assertFalse(self.sent_orders())
        self.assertEqual(2, len(set(ids)))
        await e.control_task()
        self.assertEqual(CloseType.FAILED, e.close_type)
        self.assertEqual(H.RunnableStatus.TERMINATED, e.status)
        self.assertEqual(2, strategy.buy.call_count)
        self.assertFalse(x.in_flight_orders)
        c.executors_info = [e.executor_info]
        self.now = strategy.current_timestamp + 1
        await c.update_processed_data()
        self.assertIsNone(c._refresh_wave['buy'])
        self.assertEqual([], c.determine_executor_actions())
        empty_since = c._side_empty_since['buy']
        self.assertEqual(self.now, empty_since)
        self.now = empty_since + 59
        await c.update_processed_data()
        self.assertEqual([], c.determine_executor_actions())
        self.now = empty_since + 60
        await c.update_processed_data()
        self.assertEqual('empty_side_watchdog', c._buy_dirty_reason)
        [again] = c.determine_executor_actions()
        repeated = again.executor_config
        self.assertEqual((cfg.level_id, cfg.price, cfg.amount),
                         (repeated.level_id, repeated.price, repeated.amount))
        self.assertEqual(D('1500'), repeated.amount * repeated.price)
        self.assertFalse(self.sent_orders())
        self.assertFalse(s.orders)
