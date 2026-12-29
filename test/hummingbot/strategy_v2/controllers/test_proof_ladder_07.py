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
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator
from hummingbot.strategy_v2.executors.order_executor.data_types import ExecutionStrategy
from hummingbot.strategy_v2.executors.order_executor.order_executor import OrderExecutor
from hummingbot.strategy_v2.models.base import RunnableStatus


class TestMarketExitBudget(_Harness):
    def test_dwell_allows_two_full_budget_sells(self):
        find_connectors(self)
        give_back_the_fees(self)
        with patch.object(MarketsRecorder, '_shared_instance', None):
            asyncio.run(asyncio.wait_for(self.scenario(), 4))

    async def scenario(self):
        pair = 'BTC-USD'
        dialect = RobinhoodDialect()
        venue = PolledStandIn(dialect)
        venue.set_quote(pair, 111, 113)
        venue.set_balance('USD', 1000, 1000)
        venue.set_balance('BTC', 2, 2)
        x = RobinhoodExchange(dialect.key, dialect.private_key, trading_pairs=[pair])
        x._set_current_timestamp(time.time())
        x._commit_tracking_states = MagicMock(return_value=True)

        async def request(path_url, method, data=None, **kwargs):
            body = json.dumps(data).encode() if data is not None else b''
            x._check_before_sending(SimpleNamespace(method=method))
            req = StandInRequest(method.name, path_url.split('?')[0], Message(), body, path_url)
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
        mdp.time = MagicMock(return_value=1000.0)
        ctrl = self._build(
            mdp, connector_name=x.name, trading_pair=pair,
            total_amount_quote=D('100.95'), fee_rate=D('0.0095'),
            use_wallet_balance=False, ledger_funded_budgets=True,
            event_refresh_enabled=True, passive_order_placement=True,
            out_of_range_action='market_exit', regime_dwell_seconds=30,
            buy_prices=[D(100)], buy_amounts_pct=[D(1)],
            sell_prices=[D(110)], sell_amounts_pct=[D(1)])
        await ctrl.update_processed_data()
        assert ctrl.processed_data['price_regime'] == 'above_sell_range'
        assert D(ctrl._state['owned_base']) == 0
        assert ctrl.processed_data['free_sell_budget_base'] == 0
        buy, = self._creates(ctrl.determine_executor_actions())
        cfg = buy.executor_config
        assert (cfg.side, cfg.amount, cfg.price) == (TradeType.BUY, D(1), D(100))
        assert not ctrl._sell_side_dirty
        cfg.controller_id = buy.controller_id
        strategy = SimpleNamespace(
            connectors=mdp.connectors, market_data_provider=mdp,
            controllers={ctrl.config.id: ctrl}, markets={x.name: {pair}},
            current_timestamp=1000.0,
            buy=lambda name, pair, amount, kind, price, position: x.buy(pair, amount, kind, price))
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
        ctrl.executors_info = [ex.executor_info]
        mdp.time.return_value = 1001.0
        await ctrl.update_processed_data()
        assert not self._creates(ctrl.determine_executor_actions())

        venue.fill(oid, 1, 100, '0.95')
        venue.set_balance('USD', '899.05', '899.05')
        venue.set_balance('BTC', 3, 3)
        venue.set_quote(pair, 103, 105)
        strategy.current_timestamp = 1010.0
        mdp.time.return_value = 1010.0
        await x._update_order_status()
        await x._update_balances()
        await x._update_quotes([pair])
        tracker._order_books[pair] = await x._orderbook_ds.get_new_order_book(pair)
        assert order.current_state == OrderState.FILLED
        assert ex.status == RunnableStatus.TERMINATED
        assert x.get_available_balance('BTC') == 3
        ctrl.executors_info = [ex.executor_info]
        await ctrl.update_processed_data()
        p = ctrl.processed_data
        assert p['best_ask'] == 105
        assert p['reference_price'] == 104
        assert p['price_regime'] == 'above_sell_range'
        assert ctrl._pending_price_regime == 'between_ladders'
        assert ctrl._booked_buy_fill_this_cycle
        assert ctrl._sell_side_dirty and ctrl._sell_dirty_reason == 'buy_fill'
        assert D(ctrl._state['owned_base']) == 1
        assert p['free_sell_budget_base'] == 1
        actions = ctrl.determine_executor_actions()
        assert not self._stops(actions)
        creates = self._creates(actions)
        assert len(creates) == 2
        configs = {a.executor_config.level_id: a.executor_config for a in creates}
        assert set(configs) == {'sell_110', 'sell_oob'}
        assert all(c.side == TradeType.SELL and c.price == 110 for c in configs.values())
        assert all(c.amount == 1 for c in configs.values())
        assert configs['sell_oob'].execution_strategy == ExecutionStrategy.LIMIT
        warnings = self._events(ctrl, 'range_ladder_plan_budget_invariant_violation')
        assert any(e.kwargs['side'] == 'sell' and e.kwargs['context'] == 'issued_creates'
                   and D(e.kwargs['planned_total']) == 2 and D(e.kwargs['budget']) == 1
                   for e in warnings)

        with patch.object(MarketsRecorder, 'get_instance') as recorder:
            recorder.return_value.get_all_executors.return_value = []
            recorder.return_value.get_all_positions.return_value = []
            orchestrator = ExecutorOrchestrator(strategy=strategy)
        accepted = []
        with patch.object(orchestrator, 'create_executor', side_effect=accepted.append):
            orchestrator.execute_actions(actions)
        assert len(accepted) == 2
        assert {a.executor_config.level_id for a in accepted} == {'sell_110', 'sell_oob'}
        assert sum(a.executor_config.amount for a in accepted) == 2 * p['free_sell_budget_base']
