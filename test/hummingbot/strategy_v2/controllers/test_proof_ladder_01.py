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
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.executors import executor_orchestrator as eo


class RestoredSpend:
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
        self.coin = self.PAIR.split('-')[0]
        self.stand_in.set_balance('USD', 250, 250)
        self.stand_in.set_balance(self.coin, 0, 0)
        self.stand_in.set_quote(getattr(self, 'SYMBOL', self.PAIR), 101, 102, last=101)

    async def ladder(self):
        c = self.connector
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
                                 enable_sells=False, ledger_funded_budgets=True,
                                 diagnostic_log_enabled=False)
        self.addCleanup(ladder.stop_awaiting_late_fills)
        strategy = SimpleNamespace(connectors=md.connectors, market_data_provider=md,
                                   controllers={ladder.config.id: ladder}, markets={c.name: {self.PAIR}},
                                   current_timestamp=c.current_timestamp,
                                   buy=lambda name, pair, qty, kind, price, pos: c.buy(pair, qty, kind, price))
        self.pool = eo.ExecutorOrchestrator(strategy)
        await ladder.on_start()
        ladder.executors_info = self.pool.get_executors_report()[ladder.config.id]
        await ladder.update_processed_data()
        assert ladder._purse.loaded and not ladder._purse_degraded
        return ladder

    async def issue(self, ladder):
        action, = ladder.determine_executor_actions()
        assert action.executor_config.side == TradeType.BUY
        assert action.executor_config.level_id == 'buy_100'
        # Drive the real executor one cycle at a time.
        with patch('hummingbot.strategy_v2.runnable_base.safe_ensure_future', lambda coro: coro.close()):
            self.pool.execute_actions([action])
        executor, = self.pool.active_executors[ladder.config.id]
        self.addCleanup(executor.stop_awaiting_late_fills)
        await executor.on_start()
        await executor.control_task()
        order = await self.outcome_of(executor._order.order_id)
        assert order.current_state == OrderState.OPEN
        assert order.client_order_id in self.stand_in.orders
        return executor, order

    async def reopen(self):
        if isinstance(self, RH):
            self.restore()
            await self.prepare()
        elif isinstance(self, WB):
            await self.start_anew()
        else:
            await self.restart()

    async def test_restored_fill_releases_unspent_purse(self):
        await asyncio.wait_for(self.sequence(), 3)

    async def sequence(self):
        old = await self.ladder()
        assert self.connector.get_balance('USD') == 250
        assert D(old._state['owned_quote']) == 100
        first_executor, first = await self.issue(old)
        oid = first.client_order_id
        assert 98 < first.amount * first.price <= 100
        self.stand_in.set_balance('USD', 250, 150)
        first_executor.stop()
        booking = old.finish([first_executor.executor_info], StrategyV2Base._orders_left_open(first_executor))
        assert booking['result'] == 'nothing_to_book'
        assert [r['order_id'] for r in booking['unresolved_orders']] == [oid]
        assert json.loads(old.state_path.read_text())['unresolved_orders'][0]['order_id'] == oid

        await self.reopen()
        c = self.connector
        restored = c.in_flight_orders[oid]
        current = await self.ladder()
        assert current.determine_executor_actions() == []
        assert current._unowned_order_summary['client_order_ids'] == [oid]
        assert current.read_earlier_orders()[0][1] is True

        fee = D('0.50')
        spent = restored.amount * 100 + fee
        cash = D('250') - spent
        self.stand_in.fill(oid, restored.amount, 100, fee)
        self.stand_in.set_balance('USD', cash, cash)
        self.stand_in.set_balance(self.coin, restored.amount, restored.amount)
        assert await self.read()
        await c._update_balances()
        assert restored.current_state == OrderState.FILLED
        assert restored.executed_amount_base == restored.amount
        assert oid not in c.in_flight_orders
        assert MarketsRecorder.get_instance().get_recorded_end(oid) == 'BuyOrderCompleted'
        assert c.get_available_balance('USD') == cash > 100
        await current.update_processed_data()
        entry, = current.read_earlier_orders()
        assert entry[0]['order_id'] == oid and entry[1] is False
        assert D(entry[0]['filled_base']) == restored.amount
        assert (D(current._state['owned_base']), D(current._state['owned_quote'])) == (0, 100)
        assert current._purse.fills_seen_total() == 0
        assert current.processed_data['free_buy_budget_quote'] > 98

        second_executor, second = await self.issue(current)
        assert second.client_order_id != oid
        assert second.price == first.price == 100
        assert second.amount == first.amount
        assert spent + second.price * second.amount > 100
        assert current._unowned_order_summary['count'] == 0
        assert len(self.stand_in.orders) == 2
        second_executor.stop()
        result = current.finish([second_executor.executor_info], StrategyV2Base._orders_left_open(second_executor))
        assert result['result'] == 'booked'
        assert D(current._state['owned_base']) == restored.amount
        assert D(current._state['owned_quote']) == 100 - spent
        assert current._purse.fills_seen_total() == 1


class TestRobinhood(RestoredSpend, RH):
    PAIR = 'BTC-USD'


class TestWebull(RestoredSpend, WB):
    pass


class TestCryptoCom(RestoredSpend, CC):
    pass
