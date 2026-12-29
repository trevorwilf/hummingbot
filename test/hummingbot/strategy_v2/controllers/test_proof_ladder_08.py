import asyncio
import json
import time
from decimal import Decimal as D
from email.message import Message
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import urlencode

from test.hummingbot.connector.exchange.robinhood.robinhood_dialect import find_connectors
from test.hummingbot.connector.exchange.webull.webull_dialect import WebullDialect
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PolledStandIn, StandInRequest
from test.hummingbot.strategy_v2.controllers.test_range_inventory_ladder_preflight_retry import _Harness

from hummingbot.connector.exchange.webull.webull_exchange import WebullExchange
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.strategy_v2.executors.order_executor.order_executor import OrderExecutor
from hummingbot.strategy_v2.models.base import RunnableStatus


class TestRestingBuyFees(_Harness):
    def test_fee_headroom_funds_a_second_open_buy(self):
        find_connectors(self)
        with patch.object(MarketsRecorder, '_shared_instance', None):
            asyncio.run(asyncio.wait_for(self.scenario(), 4))

    async def scenario(self):
        pair = 'BTC-USD'
        dialect = WebullDialect()
        dialect.shows_details = True
        venue = PolledStandIn(dialect)
        venue.set_balance('USD', 3000, 3000)
        venue.set_quote(pair, 101, 103)
        x = WebullExchange(dialect.app_key, dialect.app_secret, trading_pairs=[pair])
        x._set_current_timestamp(time.time())
        x._commit_tracking_states = MagicMock(return_value=True)

        async def request(path_url, method, params=None, data=None, **kwargs):
            target = path_url + ('?' + urlencode(params) if params else '')
            body = json.dumps(data).encode() if data is not None else b''
            x._check_before_sending(SimpleNamespace(method=method))
            req = StandInRequest(method.name, path_url, Message(), body, target)
            status, answer = dialect.answer(venue, req)
            assert 200 <= status < 300, answer
            return answer

        x._api_request = request
        await x._update_trading_rules()
        await x._status_polling_loop_fetch_updates()
        tracker = x.order_book_tracker
        tracker._order_books[pair] = await x._orderbook_ds.get_new_order_book(pair)
        tracker._order_books_initialized.set()
        assert x.ready and not x.is_balance_settling
        mdp = MarketDataProvider({x.name: x})
        ctrl = self._build(
            mdp, connector_name=x.name, trading_pair=pair,
            total_amount_quote=D('1010'), fee_rate=D('0.01'),
            ledger_funded_budgets=True, event_refresh_enabled=False,
            passive_order_placement=True, min_order_quote=D(5),
            buy_prices=[D(110), D(100)], buy_amounts_pct=[D(1), D(1)],
            sell_prices=[D(120)], sell_amounts_pct=[D(1)])
        strategy = SimpleNamespace(
            connectors=mdp.connectors, market_data_provider=mdp,
            current_timestamp=mdp.time(),
            buy=lambda name, pair, amount, kind, price, position: x.buy(pair, amount, kind, price))

        async def place(action):
            cfg = action.executor_config
            assert cfg.side == TradeType.BUY
            cfg.controller_id = action.controller_id
            ex = OrderExecutor(strategy, cfg, update_interval=0)
            ex._status = RunnableStatus.RUNNING
            ex.register_events()
            await ex.validate_sufficient_balance()
            assert ex.status == RunnableStatus.RUNNING
            await ex.control_task()
            oid = ex.get_custom_info()['order_id']
            while oid not in x._order_tracker.all_orders:
                await asyncio.sleep(0)
            order = x._order_tracker.all_orders[oid]
            await order.wait_until_processed_by_exchange()
            assert order.current_state == OrderState.OPEN
            assert order.exchange_order_id == venue.orders[oid].exchange_order_id
            return ex, order

        await ctrl.update_processed_data()
        assert D(ctrl._state['owned_quote']) == 1010
        assert ctrl.processed_data['free_buy_budget_quote'] == 1000
        assert ctrl.processed_data['buy_fee_headroom_quote'] == 10
        first, = self._creates(ctrl.determine_executor_actions())
        assert first.executor_config.level_id == 'buy_100'
        ex1, order1 = await place(first)
        assert order1.amount * order1.price == 1000
        assert x._holds[order1.client_order_id] == ('USD', D(1010))
        assert x.get_available_balance('USD') == 1990

        venue.set_balance('USD', 3000, 1990)
        await x._update_balances()
        assert order1.client_order_id not in x._holds
        assert x.get_available_balance('USD') == 1990
        assert order1.executed_amount_base == 0
        ctrl.executors_info = [ex1.executor_info]
        await ctrl.update_processed_data()
        assert not self._creates(ctrl.determine_executor_actions())

        venue.set_quote(pair, 111, 113)
        with patch.object(WebullExchange, 'QUOTE_POLL_INTERVAL', -1.0):
            await x._update_quotes([pair])
        tracker._order_books[pair] = await x._orderbook_ds.get_new_order_book(pair)
        await ctrl.update_processed_data()
        p = ctrl.processed_data
        assert p['best_bid'] == 111
        assert p['active_buy_reserved_quote'] == 1000
        assert p['owned_quote_free'] == 10
        assert p['free_buy_budget_quote'] == D(10) / D('1.01')
        second, = self._creates(ctrl.determine_executor_actions())
        assert second.executor_config.level_id == 'buy_110'
        ex2, order2 = await place(second)
        assert ex1.is_active and ex2.is_active
        assert order2.amount * order2.price == D('9.90')
        assert x._holds[order2.client_order_id] == ('USD', D('9.999'))
        assert set(x.in_flight_orders) == {order1.client_order_id, order2.client_order_id}
        assert len(venue.orders) == 2
        assert all(not o.is_ended and o.filled_base == 0 for o in venue.orders.values())
        cost = sum(o.amount * o.price * D('1.01') for o in x.in_flight_orders.values())
        assert cost == D('1019.999')
        assert D(3000) - x.get_available_balance('USD') == cost
        assert cost > D(ctrl._state['owned_quote'])
