import asyncio
import json
from decimal import Decimal as D
from email.message import Message
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urlsplit

import aiohttp
from yarl import URL

from test.hummingbot.connector.exchange.robinhood.robinhood_dialect import RobinhoodOrdersTestCase as RH
from test.hummingbot.connector.exchange.webull.test_webull_orders import WebullOrdersTestCase as WB
from test.hummingbot.connector.exchange.crypto_com.crypto_com_dialect import CryptoComOrdersTestCase as CC
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PolledStandIn
from test.hummingbot.strategy_v2.controllers.test_range_inventory_ladder_preflight_retry import _Harness
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.strategy_v2.executors import executor_orchestrator as eo
from hummingbot.strategy_v2.models.base import RunnableStatus


class DisabledSide:
    async def local_request(self, method, url, params=None, data=None, headers=None, **kwargs):
        target = URL(url)
        if params:
            target = target.update_query(params)
        body = (data or '').encode()
        h = Message()
        for key, value in (headers or {}).items():
            h[key] = value
        h['Host'] = urlsplit(str(url)).netloc
        h['Content-Length'] = str(len(body))
        handler = Mock(command=method, path=target.raw_path_qs, headers=h,
                       rfile=BytesIO(body), wfile=BytesIO())
        self.stand_in._handle(handler)
        raw = handler.wfile.getvalue().decode()
        return SimpleNamespace(status=handler.send_response.call_args.args[0],
                               method=method, url=target, headers={}, content_type='application/json',
                               text=AsyncMock(return_value=raw), json=AsyncMock(return_value=json.loads(raw)))

    async def asyncSetUp(self):
        self.patch(PolledStandIn, 'start', lambda server: None)
        self.patch(aiohttp.ClientSession, 'request', AsyncMock(side_effect=self.local_request))
        self.patch(eo, 'get_structured_logger')
        await asyncio.wait_for(super().asyncSetUp(), 2)
        _Harness.setUp(self)

    async def test_disabled_side_executor_replaces_cancelled_buy(self):
        await asyncio.wait_for(self.sequence(), 3)

    async def sequence(self):
        c = self.connector
        venue = self.stand_in
        coin = self.PAIR.split('-')[0]
        venue.set_balance('USD', 250, 250)
        venue.set_balance(coin, 0, 0)
        venue.set_quote(getattr(self, 'SYMBOL', self.PAIR), 101, 102, last=101)
        await getattr(self, 'update_quotes', c._update_quotes)([self.PAIR])
        tracker = c.order_book_tracker
        for pair in c.trading_pairs:
            tracker._order_books[pair] = await c._orderbook_ds.get_new_order_book(pair)
        tracker._order_books_initialized.set()
        await c._status_polling_loop_fetch_updates()
        assert c.ready and not c.is_balance_settling
        md = MarketDataProvider({c.name: c})
        ladder = _Harness._build(self, md, connector_name=c.name, trading_pair=self.PAIR,
                                 total_amount_quote=D('100'), fee_rate=D('0.01'),
                                 buy_prices=[D('100')], buy_amounts_pct=[D('1')],
                                 sell_prices=[D('110')], sell_amounts_pct=[D('1')],
                                 enable_buys=True, enable_sells=True,
                                 cancel_disabled_side_orders=False, diagnostic_log_enabled=False)
        self.addCleanup(ladder.stop_awaiting_late_fills)
        strategy = SimpleNamespace(connectors=md.connectors, market_data_provider=md,
                                   controllers={ladder.config.id: ladder}, markets={c.name: {self.PAIR}},
                                   current_timestamp=c.current_timestamp,
                                   buy=lambda name, pair, qty, kind, price, pos: c.buy(pair, qty, kind, price))
        pool = eo.ExecutorOrchestrator(strategy)
        await ladder.on_start()
        await ladder.update_processed_data()
        action, = ladder.determine_executor_actions()
        assert action.executor_config.side == TradeType.BUY
        assert action.executor_config.level_id == 'buy_100'
        with patch('hummingbot.strategy_v2.runnable_base.safe_ensure_future', lambda coro: coro.close()):
            pool.execute_actions([action])
        executor, = pool.active_executors[ladder.config.id]
        self.addCleanup(executor.stop_awaiting_late_fills)
        await executor.on_start()
        await executor.control_task()
        oid = executor._order.order_id
        first = await self.outcome_of(oid)
        assert first.current_state == OrderState.OPEN
        assert venue.orders[oid].price == 100
        assert await self.read()
        venue.set_balance('USD', 250, 150)
        await c._update_balances()

        ladder.executors_info = pool.get_executors_report()[ladder.config.id]
        assert ladder.executors_info[0].custom_info['order_id'] == oid
        ladder.update_config(ladder.config.model_copy(update={
            'enable_buys': False, 'enable_sells': False, 'cancel_disabled_side_orders': False}))
        await ladder.update_processed_data()
        assert not ladder.config.enable_buys and not ladder.config.enable_sells
        assert not ladder.config.cancel_disabled_side_orders
        assert ladder.determine_executor_actions() == []
        assert executor.status == RunnableStatus.RUNNING
        assert oid in c.in_flight_orders and not venue.orders[oid].is_ended
        assert len(venue.orders) == 1

        partial = D('0.2')
        venue.fill(oid, partial, 100, '0.10')
        venue.end_order(oid, self.dialect.CANCELED)
        venue.set_balance('USD', '229.90', '229.90')
        venue.set_balance(coin, partial, partial)
        assert await self.read()
        await c._update_balances()
        assert first.current_state == OrderState.CANCELED
        assert first.executed_amount_base == partial
        assert oid not in c.in_flight_orders
        assert executor._order is None
        assert executor.status == RunnableStatus.RUNNING
        assert executor.executed_amount_base == partial
        assert not venue.requests_for(self.dialect.CANCEL_PATH)

        await executor.control_task()
        assert executor._order is not None
        new_id = executor._order.order_id
        assert new_id != oid
        second = await self.outcome_of(new_id)
        assert second.current_state == OrderState.OPEN
        assert second.trade_type == TradeType.BUY
        assert second.executor_id == executor.config.id == first.executor_id
        assert second.amount == first.amount - partial
        assert second.price == first.price == 100
        assert set(venue.orders) == {oid, new_id}
        assert venue.orders[new_id].amount == first.amount - partial
        assert not venue.orders[new_id].is_ended
        assert not ladder.config.enable_buys and not ladder.config.enable_sells
        executor.stop()


class TestRobinhood(DisabledSide, RH):
    PAIR = 'BTC-USD'


class TestWebull(DisabledSide, WB):
    pass


class TestCryptoCom(DisabledSide, CC):
    pass
