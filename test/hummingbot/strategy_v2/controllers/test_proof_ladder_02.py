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
from hummingbot.strategy_v2.executors import executor_orchestrator as eo


class TerminalCrash:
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

    async def reopen(self):
        if isinstance(self, RH):
            self.restore()
            await self.prepare()
        elif isinstance(self, WB):
            await self.start_anew()
        else:
            await self.restart()

    async def test_terminal_fill_missing_after_crash(self):
        await asyncio.wait_for(self.sequence(), 3)

    async def sequence(self):
        old = await self.ladder()
        action, = old.determine_executor_actions()
        assert action.executor_config.side == TradeType.BUY
        with patch('hummingbot.strategy_v2.runnable_base.safe_ensure_future', lambda coro: coro.close()):
            self.pool.execute_actions([action])
        executor, = self.pool.active_executors[old.config.id]
        self.addCleanup(executor.stop_awaiting_late_fills)
        await executor.on_start()
        await executor.control_task()
        oid = executor._order.order_id
        order = await self.outcome_of(oid)
        assert order.current_state == OrderState.OPEN
        assert oid in self.stand_in.orders
        assert order.controller_id == old.config.id
        assert order.executor_id == executor.config.id
        old.executors_info = self.pool.get_executors_report()[old.config.id]
        await old.update_processed_data()
        before = json.loads(old.state_path.read_text())
        assert not before.get('unresolved_orders')
        assert D(before['owned_quote']) == 100 and D(before['owned_base']) == 0
        assert old._purse.fills_seen_total() == 0

        self.stand_in.fill(oid, order.amount, 100, '0.50')
        cash = D('250') - order.amount * 100 - D('0.50')
        self.stand_in.set_balance('USD', cash, cash)
        self.stand_in.set_balance(self.coin, order.amount, order.amount)
        assert await self.read()
        assert order.current_state == OrderState.FILLED
        assert executor.executed_amount_base == order.amount
        assert oid not in self.connector.in_flight_orders
        recorder = MarketsRecorder.get_instance()
        recorded = recorder.get_recorded_order(oid)
        assert recorded.controller_id == old.config.id
        assert recorded.executor_id == executor.config.id
        assert len(recorded.order_fills) == 1
        assert recorded.executed_amount_base == order.amount
        assert recorder.get_recorded_end(oid) == 'BuyOrderCompleted'
        with self.sql.get_new_session() as session:
            row = recorder.get_market_states(self.CONFIG_FILE, self.connector, session)
            saved = row.saved_state[oid]
            assert int(saved['last_state']) == OrderState.FILLED.value
            assert len(saved['order_fills']) == 1
        assert json.loads(old.state_path.read_text()) == before

        # Crash boundary: no controller update, finish or late-fill booking.
        previous_connector = self.connector
        await self.reopen()
        c = self.connector
        assert c is not previous_connector
        assert c._ended_orders[oid] == order.amount
        assert oid not in c._order_tracker.all_fillable_orders
        assert oid not in c._damaged_orders
        current = await self.ladder()
        assert current._state['initialized_timestamp'] == before['initialized_timestamp']
        assert c.get_balance(self.coin) == order.amount
        assert c.get_available_balance('USD') == cash
        reports = self.pool.get_executors_report()[current.config.id]
        assert reports == []
        assert current.read_earlier_orders() == []
        assert not current._state.get('unresolved_orders')
        assert D(current._state['owned_base']) == 0
        assert D(current._state['owned_quote']) == 100
        assert current.processed_data['free_buy_budget_quote'] > 98
        result = current.finish(reports, [])
        assert result['result'] == 'nothing_to_book'
        assert result['unresolved_orders'] == []
        state = json.loads(current.state_path.read_text())
        journal = json.loads(current.purse_path.read_text())
        assert (D(state['owned_base']), D(state['owned_quote'])) == (0, 100)
        assert not any(r['kind'] == 'fills_rollup' for r in journal['records'])
        assert MarketsRecorder.get_instance().get_recorded_order(oid).executed_amount_base == order.amount


class TestRobinhood(TerminalCrash, RH):
    PAIR = 'BTC-USD'


class TestWebull(TerminalCrash, WB):
    pass


class TestCryptoCom(TerminalCrash, CC):
    pass
