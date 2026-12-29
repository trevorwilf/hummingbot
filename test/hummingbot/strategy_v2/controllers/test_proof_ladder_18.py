import asyncio
import json
import unittest
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock

from aiohttp import ClientSession
from yarl import URL
from test.hummingbot.connector.exchange.crypto_com.crypto_com_dialect import CryptoComOrdersTestCase
from test.hummingbot.connector.exchange.robinhood.robinhood_dialect import RobinhoodOrdersTestCase
from test.hummingbot.connector.exchange.webull.test_webull_orders import WebullOrdersTestCase
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PolledStandIn, StandInRequest
from test.hummingbot.strategy_v2.controllers import test_range_inventory_ladder_preflight_retry as H
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.strategy_v2.executors.order_executor.order_executor import OrderExecutor


def test_distinct_rungs_reach_the_same_exchange_price():
    cases = [(RobinhoodOrdersTestCase, '100'), (WebullOrdersTestCase, '100'),
             (CryptoComOrdersTestCase, '100'), (WebullOrdersTestCase, '100.01')]
    for fixture, ask in cases:
        class Probe(fixture):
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

            async def test_pair(self):
                await asyncio.wait_for(self.exercise(), 4)

            async def exercise(self):
                x, s = self.connector, self.stand_in
                pair = 'COIN-USD' if isinstance(self, CryptoComOrdersTestCase) else 'BTC-USD'
                symbol = self.SYMBOL if isinstance(self, CryptoComOrdersTestCase) else pair
                base = pair.split('-')[0]
                s.set_quote(symbol, '99', ask, last='99.5')
                s.set_balance(base, '3', '3')
                if isinstance(self, WebullOrdersTestCase):
                    await self.update_quotes([pair])
                else:
                    await x._update_quotes([pair])
                await x._status_polling_loop_fetch_updates()
                ds = x._orderbook_ds
                ds._output = asyncio.Queue()
                for trading_pair in x.trading_pairs:
                    x.order_book_tracker._order_books[trading_pair] = await ds.get_new_order_book(trading_pair)
                x.order_book_tracker._order_books_initialized.set()
                md = MarketDataProvider({x.name: x})
                md.time = lambda: self.now
                self.assertTrue(md.ready)
                self.assertFalse(x.is_balance_settling)
                self.assertEqual(D('0.01'), x.trading_rules[pair].min_price_increment)
                h = H._Harness()
                h.setUp()
                self.addCleanup(h.doCleanups)
                raw = [D('100.011'), D('100.019')]
                c = h._build(md, connector_name=x.name, trading_pair=pair,
                             buy_prices=[95], buy_amounts_pct=[1],
                             sell_prices=raw, sell_amounts_pct=[1, 1])
                h._init_state(c, owned_quote=0, owned_base=1, seed_value=100)
                await c.update_processed_data()
                self.assertEqual(raw, c.config.sell_prices)
                self.assertTrue(c.config.passive_order_placement)
                self.assertEqual(D(ask), c.processed_data['best_ask'])
                self.assertTrue(all(price > D(ask) for price in raw))
                actions = c.determine_executor_actions()
                self.assertEqual(2, len(actions))
                configs = [a.executor_config for a in actions]
                expected = {'sell_100.011', 'sell_100.019'}
                self.assertEqual(expected, {cfg.level_id for cfg in configs})
                self.assertTrue(all(cfg.side == TradeType.SELL for cfg in configs))
                self.assertEqual([D('100.01')] * 2, [cfg.price for cfg in configs])
                self.assertEqual(D('1'), sum(cfg.amount for cfg in configs))
                strategy = MagicMock()
                strategy.connectors = md.connectors
                strategy.market_data_provider = md
                strategy.current_timestamp = self.now
                strategy.sell.side_effect = lambda name, market, amount, kind, price, position: x.sell(market, amount, kind, price)
                executors = []
                ids = []
                for cfg in configs:
                    e = OrderExecutor(strategy, cfg, update_interval=0)
                    executors.append(e)
                    e._status = H.RunnableStatus.RUNNING
                    e.register_events()
                    await e.control_task()
                    oid = e._order.order_id
                    ids.append(oid)
                    order = await self.outcome_of(oid)
                    self.assertEqual(OrderState.OPEN, order.current_state)
                    self.assertEqual(D('100.01'), order.price)
                    self.assertEqual(D('100.01'), s.orders[oid].price)
                    self.assertFalse(s.orders[oid].is_ended)
                self.assertEqual(2, len(set(ids)))
                self.assertEqual(set(ids), set(s.orders))
                self.assertEqual(set(ids), set(x.in_flight_orders))
                c.executors_info = [e.executor_info for e in executors]
                await c.update_processed_data()
                resting = c._resting_side_book(TradeType.SELL)
                self.assertEqual(expected, set(resting))
                self.assertEqual(D('1'), sum(resting.values()))
                if ask == '100.01':
                    self.assertTrue(all(s.orders[oid].price == c.processed_data['best_ask'] for oid in ids))

        result = unittest.TestResult()
        Probe('test_pair').run(result)
        assert result.testsRun == 1 and not result.skipped
        assert result.wasSuccessful(), (fixture.__name__, ask, result.failures, result.errors)
