import asyncio
import json
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock

from aiohttp import ClientSession
from yarl import URL
from test.hummingbot.connector.exchange.crypto_com.crypto_com_dialect import CryptoComOrdersTestCase
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PolledStandIn, StandInRequest
from test.hummingbot.strategy_v2.controllers import test_range_inventory_ladder_preflight_retry as H
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.trade_fee import TokenAmount
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.strategy_v2.executors.order_executor.order_executor import OrderExecutor
from hummingbot.strategy_v2.models.executors import CloseType


class TestBaseFee(CryptoComOrdersTestCase):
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

    async def test_base_fee_moves_quote_and_exposes_external_coins(self):
        await asyncio.wait_for(self.exercise(), 4)

    async def exercise(self):
        x, s = self.connector, self.stand_in
        self.dialect.fee_token = 'COIN'
        s.set_quote(self.SYMBOL, 101, 102, last='101.5')
        s.set_balance('COIN', '3', '3')
        s.set_balance('USD', '101', '101')
        await x._update_quotes([self.PAIR])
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
        self.assertEqual(D('0'), D(c._state['owned_base']))
        self.assertEqual(D('101'), D(c._state['owned_quote']))
        [action] = c.determine_executor_actions()
        cfg = action.executor_config
        self.assertEqual((TradeType.BUY, D('1'), D('100')), (cfg.side, cfg.amount, cfg.price))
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
        s.fill(oid, '1', '100', '0.0025')
        s.set_balance('COIN', '3.9975', '3.9975')
        s.set_balance('USD', '1', '1')
        await x._status_polling_loop_fetch_updates()
        self.assertFalse(x.is_balance_settling)
        self.assertEqual(OrderState.FILLED, order.current_state)
        self.assertEqual(CloseType.POSITION_HOLD, e.close_type)
        [fill] = order.order_fills.values()
        self.assertEqual([TokenAmount('COIN', D('0.0025'))], fill.fee.flat_fees)
        self.assertEqual(D('0.25'), e.get_custom_info()['cum_fees_quote'])
        self.assertEqual(D('0.9975'), x.get_balance('COIN') - D('3'))
        self.assertEqual(D('100'), D('101') - x.get_balance('USD'))
        c.executors_info = [e.executor_info]
        self.now += 1
        await c.update_processed_data()
        self.assertEqual(D('1'), D(c._state['owned_base']))
        self.assertEqual(D('0.75'), D(c._state['owned_quote']))
        self.assertEqual(D('1'), c.processed_data['free_sell_budget_base'])
        sells = [a.executor_config for a in c.determine_executor_actions()
                 if isinstance(a, H.CreateExecutorAction) and a.executor_config.side == TradeType.SELL]
        self.assertEqual(1, len(sells))
        self.assertEqual(D('1'), sells[0].amount)
        self.assertEqual(D('0.0025'), sells[0].amount - (x.get_balance('COIN') - D('3')))
