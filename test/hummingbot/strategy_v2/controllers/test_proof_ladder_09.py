import asyncio
import json
import time
from decimal import Decimal as D
from email.message import Message
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from test.hummingbot.connector.exchange.robinhood.robinhood_dialect import (
    RobinhoodDialect, find_connectors, give_back_the_fees,
)
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PolledStandIn, StandInRequest
from test.hummingbot.strategy_v2.controllers.test_range_inventory_ladder_preflight_retry import _Harness

from hummingbot.connector.exchange.robinhood.robinhood_exchange import RobinhoodExchange
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.utilities.polled_exchange import polled_exchange_base
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.strategy_v2.executors.order_executor.order_executor import OrderExecutor
from hummingbot.strategy_v2.models.base import RunnableStatus


class TestReseedBeforeBalanceRefresh(_Harness):
    def test_stale_cash_consumes_reseed_and_absorbs_sale(self):
        find_connectors(self)
        give_back_the_fees(self)
        with patch.object(MarketsRecorder, '_shared_instance', None):
            asyncio.run(asyncio.wait_for(self.scenario(), 4))

    async def scenario(self):
        pair = 'BTC-USD'
        dialect = RobinhoodDialect()
        venue = PolledStandIn(dialect)
        venue.set_quote(pair, 99, 101)
        venue.set_balance('USD', 60, 60)
        venue.set_balance('BTC', '0.4', '0.4')
        x = RobinhoodExchange(dialect.key, dialect.private_key, trading_pairs=[pair])
        x._set_current_timestamp(time.time())
        x._commit_tracking_states = MagicMock(return_value=True)
        reads = []

        async def request(path_url, method, data=None, **kwargs):
            path = path_url.split('?')[0]
            body = json.dumps(data).encode() if data is not None else b''
            x._check_before_sending(SimpleNamespace(method=method))
            req = StandInRequest(method.name, path, Message(), body, path_url)
            status, answer = dialect.answer(venue, req)
            assert 200 <= status < 300, answer
            if method.name == 'GET':
                reads.append(path)
            return answer

        x._api_request = request
        await x._update_trading_rules()
        await x._status_polling_loop_fetch_updates()
        tracker = x.order_book_tracker
        tracker._order_books[pair] = await x._orderbook_ds.get_new_order_book(pair)
        tracker._order_books_initialized.set()
        assert x.ready and not x.is_balance_settling
        assert x.BALANCE_POLL_INTERVAL == 30
        mdp = MarketDataProvider({x.name: x})
        mdp.time = MagicMock(return_value=1000.0)
        ctrl = self._build(
            mdp, connector_name=x.name, trading_pair=pair,
            total_amount_quote=D(100), use_wallet_balance=True,
            claimed_base_value_quote=D(40), ledger_funded_budgets=True,
            enable_buys=False, fee_rate=D('0.0095'),
            buy_prices=[D(90)], buy_amounts_pct=[D(1)],
            sell_prices=[D(110)], sell_amounts_pct=[D(1)])
        await ctrl.update_processed_data()
        assert D(ctrl._state['owned_quote']) == 60
        assert D(ctrl._state['owned_base']) == D('0.4')
        sell, = self._creates(ctrl.determine_executor_actions())
        cfg = sell.executor_config
        assert (cfg.side, cfg.price, cfg.amount) == (TradeType.SELL, D(110), D('0.4'))
        cfg.controller_id = sell.controller_id
        strategy = SimpleNamespace(
            connectors=mdp.connectors, market_data_provider=mdp,
            current_timestamp=1000.0,
            sell=lambda name, pair, amount, kind, price, position: x.sell(pair, amount, kind, price))
        ex = OrderExecutor(strategy, cfg, update_interval=0)
        ex._status = RunnableStatus.RUNNING
        ex.register_events()
        await ex.control_task()
        oid = ex.get_custom_info()['order_id']
        while oid not in x._order_tracker.all_orders:
            await asyncio.sleep(0)
        order = x._order_tracker.all_orders[oid]
        await order.wait_until_processed_by_exchange()
        assert order.current_state == OrderState.OPEN
        assert order.exchange_order_id == venue.orders[oid].exchange_order_id
        assert x._holds[oid] == ('BTC', D('0.4'))

        values = ctrl.config.model_dump(exclude_unset=True)
        values.update(reseed_fund_from_wallet_once=True, reseed_fund_target_quote=D(100))
        ctrl.update_config(type(ctrl.config).model_validate(values))
        assert ctrl.config.reseed_min_claim_fraction == D('0.5')
        venue.set_balance('BTC', '0.4', 0)
        await x._update_balances()
        assert oid not in x._holds
        assert x.get_available_balance('BTC') == 0
        assert x.get_available_balance('USD') == 60
        assert order.current_state == OrderState.OPEN
        ctrl.executors_info = [ex.executor_info]
        mdp.time.return_value = 1001.0
        await ctrl.update_processed_data()
        assert 'last_reseed_token' not in ctrl._state
        assert len(self._events(ctrl, 'range_ladder_reseed_deferred_active_orders')) == 1
        cash_reads = reads.count(dialect.ACCOUNTS_PATH)
        coin_reads = reads.count(dialect.HOLDINGS_PATH)
        assert cash_reads == coin_reads == 2
        cached_at = x._balances_asked_at

        venue.fill(oid, '0.4', 110, '0.418')
        venue.set_balance('USD', '103.582', '103.582')
        venue.set_balance('BTC', 0, 0)
        strategy.current_timestamp = 1011.0
        mdp.time.return_value = 1011.0
        with patch.object(polled_exchange_base, 'time', wraps=time) as clock:
            clock.monotonic.return_value = cached_at + 10
            await x._status_polling_loop_fetch_updates()
            assert reads.count(dialect.ACCOUNTS_PATH) == cash_reads
            assert reads.count(dialect.HOLDINGS_PATH) == coin_reads
            assert dialect.ORDERS_PATH in reads
            assert x._balances_asked_at == cached_at
            assert x.ready and not x.is_balance_settling
            assert x.get_available_balance('USD') == 60
            assert order.current_state == OrderState.FILLED
            assert oid not in x.in_flight_orders
            info = ex.executor_info
            assert info.status == RunnableStatus.TERMINATED
            assert info.custom_info['filled_amount_base'] == D('0.4')
            assert info.custom_info['filled_amount_quote'] == 44
            assert info.custom_info['cum_fees_quote'] == D('0.418')
            ctrl.executors_info = [info]
            await ctrl.update_processed_data()
            assert ctrl._state['last_reseed_token'] == '0:100'
            assert D(ctrl._state['seed_value_quote']) == 60
            assert D(ctrl._state['owned_quote']) == 60
            assert D(ctrl._state['owned_base']) == 0
            progress = ctrl._state['booked_fill_progress'][info.id]
            assert D(progress['base']) == D('0.4')
            assert D(progress['quote']) == 44
            assert D(progress['fees']) == D('0.418')
            assert not ctrl._booked_sell_fill_this_cycle
            assert ctrl.has_booked(info)

            clock.monotonic.return_value = cached_at + 31
            mdp.time.return_value = 1032.0
            await x._status_polling_loop_fetch_updates()
            assert reads.count(dialect.ACCOUNTS_PATH) == cash_reads + 1
            assert reads.count(dialect.HOLDINGS_PATH) == coin_reads + 1
            assert x.get_available_balance('USD') == D('103.582')
            await ctrl.update_processed_data()
            mdp.time.return_value = 1033.0
            await ctrl.update_processed_data()

        assert len(self._events(ctrl, 'range_ladder_fund_reseeded')) == 1
        assert not self._events(ctrl, 'range_ladder_fill_booked')
        assert not self._events(ctrl, 'range_ladder_ledger_update_error')
        assert ctrl.processed_data['available_quote_balance'] == D('103.582')
        assert D(ctrl._state['owned_quote']) == 60
        saved = json.loads(ctrl.state_path.read_text(encoding='utf-8'))
        assert saved['last_reseed_token'] == '0:100'
        assert D(saved['owned_quote']) == D(saved['seed_value_quote']) == 60
        assert D(saved['booked_fill_progress'][info.id]['quote']) == 44
