import asyncio
import json
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock

from aiohttp import ClientSession
from yarl import URL
from test.hummingbot.connector.exchange.robinhood.robinhood_dialect import RobinhoodOrdersTestCase
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PolledStandIn, StandInRequest
from test.hummingbot.strategy_v2.controllers import test_range_inventory_ladder_preflight_retry as H
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.data_feed.market_data_provider import MarketDataProvider


class TestRestoredPurse(RobinhoodOrdersTestCase):
    def reply(self, method, url, params=None, data=None, headers=None, **kwargs):
        u = URL(url)
        if params:
            u = u.update_query(params)
        req = StandInRequest(method, u.path, headers or {}, (data or '').encode(), u.raw_path_qs)
        self.stand_in.requests.append(req)
        status, body = self.dialect.answer(self.stand_in, req)
        return MagicMock(status=status, method=method, url=u, content_type='application/json',
                         text=AsyncMock(return_value=json.dumps(body)), json=AsyncMock(return_value=body))

    async def asyncSetUp(self):
        self.patch(PolledStandIn, 'start', return_value=None)
        self.patch(ClientSession, 'request', new=AsyncMock(side_effect=self.reply))
        await asyncio.wait_for(super().asyncSetUp(), 4)
        self.h = H._Harness()
        self.h.setUp()
        self.addCleanup(self.h.doCleanups)

    async def ladder(self):
        x = self.connector
        ds = x._orderbook_ds
        ds._output = asyncio.Queue()
        for pair in x.trading_pairs:
            x.order_book_tracker._order_books[pair] = await ds.get_new_order_book(pair)
        x.order_book_tracker._order_books_initialized.set()
        md = MarketDataProvider({x.name: x})
        md.time = lambda: self.now
        return self.h._build(md, connector_name=x.name, trading_pair='BTC-USD',
                             total_amount_quote=D('100'), fee_rate=D('0.0095'),
                             ledger_overclaim_reanchor_seconds=120,
                             buy_prices=[99], buy_amounts_pct=[1],
                             sell_prices=[110], sell_amounts_pct=[1])

    async def test_restored_buy_permanently_reduces_purse(self):
        await asyncio.wait_for(self.exercise(), 4)

    async def exercise(self):
        s = self.stand_in
        s.set_balance('USD', 100, 100)
        s.set_balance('BTC', 0, 0)
        await self.connector._status_polling_loop_fetch_updates()
        old = await self.ladder()
        await old.update_processed_data()
        self.assertEqual(D('100'), D(old._state['owned_quote']))
        order = await self.new_order(amount='0.4', price='99.06')
        self.assertEqual(OrderState.OPEN, order.current_state)
        oid = order.client_order_id
        hold = self.connector._cost_of_open_part(order)
        self.assertEqual(D('40.00'), hold.quantize(D('0.01')))
        s.set_balance('USD', 100, 60)
        s.hide_order(oid)
        self.restore()
        await self.prepare()
        x = self.connector
        c = await self.ladder()
        start = self.now
        for elapsed in (0, 60, 119, 121):
            self.now = start + elapsed
            x._set_current_timestamp(self.now)
            reads = len(s.requests_for(self.LIST))
            await x._status_polling_loop_fetch_updates()
            self.assertGreater(len(s.requests_for(self.LIST)), reads)
            self.assertTrue(x.ready)
            self.assertFalse(x.is_balance_settling)
            self.assertEqual(OrderState.OPEN, x.in_flight_orders[oid].current_state)
            self.assertEqual(D('60'), x.get_balance('USD'))
            await c.update_processed_data()
            self.assertEqual(D('100' if elapsed < 120 else '60'), D(c._state['owned_quote']))
        restored = x.in_flight_orders[oid]
        s.hide_order(oid, seconds=0)
        await x._status_polling_loop_fetch_updates()
        await x._update_balances()
        self.assertEqual(D('60') + hold, x.get_balance('USD'))
        self.assertEqual(D('100.00'), x.get_balance('USD').quantize(D('0.01')))
        s.end_order(oid, self.dialect.CANCELED)
        s.set_balance('USD', 100, 100)
        await x._status_polling_loop_fetch_updates()
        await x._update_balances()
        self.assertEqual(OrderState.CANCELED, restored.current_state)
        self.assertEqual(D('0'), restored.executed_amount_base)
        self.assertNotIn(oid, x.in_flight_orders)
        self.assertEqual(D('100'), x.get_balance('USD'))
        for elapsed in (130, 300, 2000):
            self.now = start + elapsed
            await c.update_processed_data()
            self.assertEqual(D('60'), D(c._state['owned_quote']))
        saved = json.loads(self.h._state_path.read_text(encoding='utf-8'))
        self.assertEqual(D('60'), D(saved['owned_quote']))
