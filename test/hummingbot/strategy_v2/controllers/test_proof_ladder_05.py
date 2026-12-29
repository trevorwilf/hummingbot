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
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.strategy_v2.executors import executor_orchestrator as eo
from hummingbot.strategy_v2.executors.order_executor.data_types import ExecutionStrategy
from hummingbot.strategy_v2.models.base import RunnableStatus


class PassiveRetry:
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

    async def quote(self, bid, ask):
        c = self.connector
        self.stand_in.set_quote(getattr(self, 'SYMBOL', self.PAIR), bid, ask, last=bid)
        await getattr(self, 'update_quotes', c._update_quotes)([self.PAIR])
        tracker = c.order_book_tracker
        for pair in c.trading_pairs:
            tracker._order_books[pair] = await c._orderbook_ds.get_new_order_book(pair)
        tracker._order_books_initialized.set()
        q = c._last_good_quote(self.PAIR)
        assert q is not None and not q.is_old
        assert (q.book.bids[0][0], q.book.asks[0][0]) == (bid, ask)
        return q

    def wire_orders(self):
        # Read the actual serialized requests captured by the venue stand-in.
        if isinstance(self, RH):
            return [(r['client_order_id'], r['type'].upper(), D(r['limit_order_config']['limit_price']),
                     tuple(r.get('exec_inst', []))) for r in self.sent_orders()]
        if isinstance(self, WB):
            return [(r['client_order_id'], r['order_type'], D(r['limit_price']),
                     tuple(r.get('exec_inst', []))) for r in self.sent_orders()]
        return [(r['client_oid'], r['type'], D(r['price']), tuple(r.get('exec_inst', [])))
                for r in self.parameters_of(self.dialect.PLACE_PATH)]

    async def test_retry_bypasses_current_passive_eligibility(self):
        await asyncio.wait_for(self.sequence(), 3)

    async def sequence(self):
        c = self.connector
        venue = self.stand_in
        venue.set_balance('USD', 250, 250)
        venue.set_balance(self.PAIR.split('-')[0], 0, 0)
        initial_quote = await self.quote(101, 102)
        await c._status_polling_loop_fetch_updates()
        assert c.ready and not c.is_balance_settling
        md = MarketDataProvider({c.name: c})
        ladder = _Harness._build(self, md, connector_name=c.name, trading_pair=self.PAIR,
                                 total_amount_quote=D('100'), fee_rate=D('0.01'),
                                 buy_prices=[D('100')], buy_amounts_pct=[D('1')],
                                 sell_prices=[D('110')], sell_amounts_pct=[D('1')],
                                 enable_sells=False, passive_order_placement=True,
                                 out_of_range_action='dormant', diagnostic_log_enabled=False)
        self.addCleanup(ladder.stop_awaiting_late_fills)
        strategy = SimpleNamespace(connectors=md.connectors, market_data_provider=md,
                                   controllers={ladder.config.id: ladder}, markets={c.name: {self.PAIR}},
                                   current_timestamp=c.current_timestamp,
                                   buy=lambda name, pair, qty, kind, price, pos: c.buy(pair, qty, kind, price))
        pool = eo.ExecutorOrchestrator(strategy)
        await ladder.on_start()
        await ladder.update_processed_data()
        assert ladder.processed_data['best_bid'] == 101
        assert ladder._can_place_buy_level(D('100'))
        action, = ladder.determine_executor_actions()
        cfg = action.executor_config
        assert cfg.price == 100 and cfg.level_id == 'buy_100' and cfg.side == TradeType.BUY
        maker = isinstance(self, CC)
        assert cfg.execution_strategy == (ExecutionStrategy.LIMIT_MAKER if maker else ExecutionStrategy.LIMIT)
        if isinstance(self, RH):
            venue.refuse_next(self.PLACE, 400, 'validation_error')
        elif isinstance(self, WB):
            venue.refuse_next(self.dialect.PLACE_PATH, 417, 'TRADING_SESSION_MUST_BE_CORE')
        else:
            venue.refuse_next(self.dialect.PLACE_PATH, 400, '318')

        with patch('hummingbot.strategy_v2.runnable_base.safe_ensure_future', lambda coro: coro.close()):
            pool.execute_actions([action])
        executor, = pool.active_executors[ladder.config.id]
        self.addCleanup(executor.stop_awaiting_late_fills)
        await executor.on_start()
        await executor.control_task()
        oid = executor._order.order_id
        first = await self.outcome_of(oid)
        flags = ('POST_ONLY',) if maker else ()
        assert self.wire_orders() == [(oid, 'LIMIT', D('100'), flags)]
        assert first.current_state == OrderState.FAILED
        assert oid not in venue.orders and oid not in c.in_flight_orders
        failures = [event for event in self.events if getattr(event, 'order_id', None) == oid
                    and type(event).__name__ == 'MarketOrderFailureEvent']
        assert len(failures) == 1 and failures[0].error_type == 'PolledRefusalError'
        assert executor._order is None and executor._current_retries == 1
        assert executor.status == RunnableStatus.RUNNING

        fresh = await self.quote(98, 99)
        assert fresh.request > initial_quote.request
        await c._update_balances()
        ladder.executors_info = pool.get_executors_report()[ladder.config.id]
        await ladder.update_processed_data()
        assert (ladder.processed_data['best_bid'], ladder.processed_data['best_ask']) == (98, 99)
        assert not ladder._can_place_buy_level(D('100'))
        assert not ladder._can_place_buy_level(D('98'))
        assert ladder.determine_executor_actions() == []
        assert len(self.wire_orders()) == 1

        await executor.control_task()
        assert executor._order is not None
        retry_id = executor._order.order_id
        assert retry_id != oid
        retry = await self.outcome_of(retry_id)
        assert retry.current_state == OrderState.OPEN
        assert retry.executor_id == first.executor_id == executor.config.id
        assert retry.amount == first.amount and retry.trade_type == TradeType.BUY
        assert not fresh.is_old and c._last_good_quote(self.PAIR) is fresh
        expected_price = D('98') if maker else D('100')
        assert self.wire_orders() == [(oid, 'LIMIT', D('100'), flags),
                                     (retry_id, 'LIMIT', expected_price, flags)]
        assert set(venue.orders) == {retry_id}
        assert venue.orders[retry_id].price == retry.price == expected_price
        if maker:
            assert retry.order_type == OrderType.LIMIT_MAKER
            assert retry.price == ladder.processed_data['best_bid'] < cfg.price
        else:
            assert retry.order_type == OrderType.LIMIT
            assert retry.price > ladder.processed_data['best_ask']
        executor.stop()


class TestRobinhood(PassiveRetry, RH):
    PAIR = 'BTC-USD'


class TestWebull(PassiveRetry, WB):
    pass


class TestCryptoCom(PassiveRetry, CC):
    pass
