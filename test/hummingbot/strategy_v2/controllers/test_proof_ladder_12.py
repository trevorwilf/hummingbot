import asyncio
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock

from aiohttp import ClientSession
from yarl import URL
from test.hummingbot.connector.exchange.webull.test_webull_orders import WebullOrdersTestCase, REPORTED
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PolledStandIn, StandInRequest
from test.hummingbot.strategy_v2.controllers import test_range_inventory_ladder_preflight_retry as H
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.strategy_v2.executors.order_executor.order_executor import OrderExecutor
from hummingbot.strategy_v2.models.executors import CloseType


class TestNamedZero(WebullOrdersTestCase):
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

    async def test_known_zero_is_charged_through_final_booking(self):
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
        await c.update_processed_data()
        [action] = c.determine_executor_actions()
        cfg = action.executor_config
        self.assertEqual((D('1'), D('100')), (cfg.amount, cfg.price))
        strategy = MagicMock()
        strategy.connectors = md.connectors
        strategy.market_data_provider = md
        strategy.current_timestamp = self.now
        strategy.buy.side_effect = lambda name, pair, amount, kind, price, position: x.buy(pair, amount, kind, price)
        e = OrderExecutor(strategy, cfg, update_interval=0)
        e._status = H.RunnableStatus.RUNNING
        e.register_events()
        await e.control_task()
        oid = e._order.order_id
        order = await self.outcome_of(oid)
        self.assertEqual(OrderState.OPEN, order.current_state)
        for n in (1, 2):
            s.fill(oid, '0.5', '100', '0')
            row = self.row_of(order)
            self.assertEqual(D('0'), D(row['commission']['actual_commission']))
            self.assertEqual([], row['fees'])
            self.assertTrue(await self.read())
            self.assertEqual([(D('0'), REPORTED)] * n, self.fees_of(order))
            info = e.executor_info
            self.assertEqual(D('0'), info.custom_info['cum_fees_quote'])
            self.assertEqual(D('50') * n, info.custom_info['filled_amount_quote'])
            c.executors_info = [info]
            await c.update_processed_data()
            progress = c._state['booked_fill_progress'][info.id]
            self.assertEqual(D('0.5') * n, D(progress['fees']))
            self.assertEqual(D('101') - D('50.5') * n, D(c._state['owned_quote']))
        self.assertEqual(OrderState.FILLED, order.current_state)
        self.assertEqual(CloseType.POSITION_HOLD, e.close_type)
        self.assertNotIn(oid, x.in_flight_orders)
        result = c.finish([e.executor_info], [])
        self.assertIsNone(result['reason'])
        self.assertFalse(result.get('unavailable_fees'))
        self.assertEqual(D('0'), order.cumulative_fee_paid('USD'))
        self.assertEqual(D('1'), D(c._state['owned_base']))
        self.assertEqual(D('0'), D(c._state['owned_quote']))
        self.assertEqual(D('1'), D(c._state['booked_fill_progress'][cfg.id]['fees']))
