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


class TestReplacementFill(_Harness):
    def test_replacement_fill_is_missing_from_live_purse(self):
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
            min_order_quote=D('10'), enable_sells=False,
            buy_prices=[D('110'), D('100')], buy_amounts_pct=[D(1), D(1)],
            sell_prices=[D('120')], sell_amounts_pct=[D(1)])
        await ctrl.update_processed_data()
        first, = self._creates(ctrl.determine_executor_actions())
        cfg = first.executor_config
        assert (cfg.side, cfg.price, cfg.amount) == (TradeType.BUY, D(100), D(10))
        cfg.controller_id = first.controller_id
        strategy = SimpleNamespace(
            connectors=mdp.connectors, market_data_provider=mdp,
            current_timestamp=mdp.time(),
            buy=lambda name, pair, amount, kind, price, position: x.buy(pair, amount, kind, price))
        ex = OrderExecutor(strategy, cfg, update_interval=0)
        ex._status = RunnableStatus.RUNNING
        ex.register_events()

        async def place_next():
            await ex.control_task()
            oid = ex.get_custom_info()['order_id']
            while oid not in x._order_tracker.all_orders:
                await asyncio.sleep(0)
            order = x._order_tracker.all_orders[oid]
            await order.wait_until_processed_by_exchange()
            assert order.current_state == OrderState.OPEN
            assert order.exchange_order_id == venue.orders[oid].exchange_order_id
            return order

        original = await place_next()
        venue.fill(original.client_order_id, 4, 100, 4)
        venue.set_balance('USD', 2596, 1990)
        venue.set_balance('BTC', 4, 4)
        await x._status_polling_loop_fetch_updates()
        ctrl.executors_info = [ex.executor_info]
        await ctrl.update_processed_data()
        assert D(ctrl._state['owned_base']) == 4
        assert D(ctrl._state['owned_quote']) == 606
        assert ctrl.processed_data['free_buy_budget_quote'] < 10
        assert not self._creates(ctrl.determine_executor_actions())

        venue.end_order(original.client_order_id, dialect.CANCELED)
        await x._update_order_status()
        assert original.current_state == OrderState.CANCELED
        assert ex.status == RunnableStatus.RUNNING
        replacement = await place_next()
        assert replacement.client_order_id != original.client_order_id
        assert replacement.amount == 6
        venue.fill(replacement.client_order_id, 2, 100, 2)
        venue.set_balance('USD', 2394, 1990)
        venue.set_balance('BTC', 6, 6)
        await x._status_polling_loop_fetch_updates()
        assert replacement.current_state == OrderState.PARTIALLY_FILLED
        assert replacement.executed_amount_base == 2
        assert not x.is_balance_settling

        venue.set_quote(pair, 111, 113)
        with patch.object(WebullExchange, 'QUOTE_POLL_INTERVAL', -1.0):
            await x._update_quotes([pair])
        tracker._order_books[pair] = await x._orderbook_ds.get_new_order_book(pair)
        info = ex.executor_info
        assert info.is_active
        assert info.custom_info['order_id'] == replacement.client_order_id
        assert info.custom_info['filled_amount_base'] == 6
        assert info.custom_info['filled_amount_quote'] == 600
        assert info.custom_info['cum_fees_quote'] == 6
        ctrl.executors_info = [info]
        await ctrl.update_processed_data()
        progress = ctrl._state['booked_fill_progress'][info.id]
        assert (D(progress['base']), D(progress['quote'])) == (D(4), D(400))
        assert D(ctrl._state['owned_base']) == 4
        assert D(ctrl._state['owned_quote']) == 606
        assert not ctrl._booked_buy_fill_this_cycle
        assert ctrl.processed_data['active_buy_reserved_quote'] == 400
        assert ctrl.processed_data['free_buy_budget_quote'] == D(206) / D('1.01')
        extra, = self._creates(ctrl.determine_executor_actions())
        new = extra.executor_config
        assert new.side == TradeType.BUY and new.level_id == 'buy_110'
        assert new.price * new.amount > 200
        committed = D(606) + D(400) * D('1.01')
        assert committed == D(1010)
        assert committed + new.price * new.amount > D(1010)
        assert x.get_available_balance('USD') > new.price * new.amount * D('1.01')
