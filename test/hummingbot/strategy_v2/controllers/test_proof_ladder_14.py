import asyncio
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock

import yaml
from aiohttp import ClientSession
from yarl import URL
from test.hummingbot.connector.exchange.webull.test_webull_orders import WebullOrdersTestCase
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PolledStandIn, StandInRequest
from test.hummingbot.strategy_v2.controllers import test_range_inventory_ladder_preflight_retry as H
from hummingbot.data_feed.market_data_provider import MarketDataProvider


class TestInitialReserve(WebullOrdersTestCase):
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

    async def test_reserve_alone_blocks_both_sides(self):
        await asyncio.wait_for(self.exercise(), 4)

    async def exercise(self):
        x, s = self.connector, self.stand_in
        self.dialect.instruments[0].update(lot_size='0.00000001', min_trade_qty='0.00000001')
        s.set_quote(self.PAIR, 60000, 60001)
        s.set_balance('BTC', '0.01', '0.01')
        s.set_balance('USD', 1000, 1000)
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
        self.assertFalse(x.is_balance_settling)
        self.assertFalse(x.in_flight_orders)
        self.assertFalse(s.orders)
        self.assertEqual(D('1000'), x.get_available_balance('USD'))
        self.assertEqual(D('0.01'), x.get_balance('BTC'))
        reserve = x.get_balance('BTC') - x.get_available_balance('BTC')
        self.assertEqual(D('0.0000375'), reserve)
        h = H._Harness()
        h.setUp()
        self.addCleanup(h.doCleanups)
        opts = dict(connector_name=x.name, trading_pair=self.PAIR,
                    buy_prices=[59000], buy_amounts_pct=[1],
                    sell_prices=[61000], sell_amounts_pct=[1])
        c = h._build(md, **opts)
        self.assertFalse(c.config.allow_initialize_with_unavailable_wallet_funds)
        self.assertTrue(c.config.enable_buys and c.config.enable_sells)
        self.assertGreater(reserve, c.INITIALIZATION_UNAVAILABLE_BALANCE_TOLERANCE)
        for _ in range(3):
            self.now += 30
            await x._status_polling_loop_fetch_updates()
            await c.update_processed_data()
            self.assertTrue(c.processed_data['market_data_ready'])
            self.assertFalse(c.processed_data['initialization_ready'])
            self.assertEqual('unavailable_wallet_funds_at_init', c.processed_data['initialization_blocked_reason'])
            self.assertFalse(c._state.get('initialized'))
            self.assertEqual([], c.determine_executor_actions())
            self.assertFalse(h._state_path.exists())
        sample = yaml.safe_load((H._CTRL_DIR / 'conf_range_inventory_ladder.yml').read_text(encoding='utf-8'))
        allow = sample['allow_initialize_with_unavailable_wallet_funds']
        self.assertIs(allow, True)
        enabled = h._build(md, **opts, allow_initialize_with_unavailable_wallet_funds=allow)
        await enabled.update_processed_data()
        self.assertTrue(enabled.processed_data['initialization_ready'])
        self.assertTrue(enabled._state['initialized'])
        self.assertTrue(enabled.determine_executor_actions())
