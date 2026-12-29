import asyncio
import json
from decimal import Decimal as D

from test.hummingbot.strategy_v2.controllers.test_range_inventory_ladder_ledger_funded_budgets import (
    _Harness, _make_mdp,
)
from test.hummingbot.strategy_v2.controllers.test_range_inventory_ladder_out_of_range_exit import _set_prices

from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.strategy_v2.models.executor_actions import CreateExecutorAction


class TestReseedClaimLimit(_Harness):
    def test_smaller_reseed_claims_three_times_its_target(self):
        for venue in ('robinhood', 'webull', 'crypto_com'):
            with self.subTest(venue=venue):
                balances = {
                    'BTC': (D(4), D(4)),
                    'USD': (D(1000), D(1000)),
                }
                mdp = _make_mdp(balances=balances, mid=100, bid=99, ask=101)
                connector = mdp.get_connector.return_value
                connector.ready = True
                connector.is_balance_settling = False
                connector.supported_order_types.return_value = (
                    [OrderType.LIMIT, OrderType.LIMIT_MAKER]
                    if venue == 'crypto_com' else [OrderType.LIMIT])
                ctrl = self._build(
                    mdp, cid='claim-' + venue, pair='BTC-USD', connector_name=venue,
                    total_amount_quote=D(600), max_fund_value_quote=D(1000),
                    use_wallet_balance=True, claimed_base_value_quote=D(300),
                    ledger_funded_budgets=True, event_refresh_enabled=False,
                    passive_order_placement=True,
                    buy_prices=[D(99)], buy_amounts_pct=[D(1)],
                    sell_prices=[D(101)], sell_amounts_pct=[D(1)])
                asyncio.run(ctrl.update_processed_data())
                assert ctrl.processed_data['initialization_ready']
                assert D(ctrl._state['seed_value_quote']) == 600
                assert D(ctrl._state['owned_quote']) == 300
                assert D(ctrl._state['owned_base']) == 3
                assert ctrl.determine_executor_actions() == []
                assert not ctrl.executors_info
                assert 'last_reseed_token' not in ctrl._state

                values = ctrl.config.model_dump(exclude_unset=True)
                values.update(reseed_fund_from_wallet_once=True,
                              reseed_fund_target_quote=D(100))
                updated = type(ctrl.config).model_validate(values)
                assert updated.total_amount_quote == 600
                assert updated.claimed_base_value_quote == 300
                assert updated.claimed_base_amount is None
                ctrl.update_config(updated)
                assert ctrl.config.reseed_fund_target_quote == 100
                mdp.time.return_value = 1001.0
                asyncio.run(ctrl.update_processed_data())
                events = self._events(ctrl, 'range_ladder_fund_reseeded')
                assert len(events) == 1
                event = events[0].kwargs
                assert event['claim_source'] == 'claimed_base_value_quote'
                assert D(event['target_quote']) == 100
                assert D(event['new_seed_value_quote']) == 300
                assert ctrl._state['last_reseed_token'] == '0:100'
                assert D(ctrl._state['owned_quote']) == 0
                assert D(ctrl._state['owned_base']) == 3
                assert D(ctrl._state['reserve_base_balance']) == 1
                assert D(ctrl._state['seed_value_quote']) == 300
                saved = json.loads(ctrl.state_path.read_text(encoding='utf-8'))
                assert saved['last_reseed_token'] == '0:100'
                assert D(saved['owned_base']) == 3
                assert D(saved['seed_value_quote']) == 300

                _set_prices(mdp, mid=100, bid='99.5', ask='100.5')
                mdp.time.return_value = 1002.0
                asyncio.run(ctrl.update_processed_data())
                p = ctrl.processed_data
                assert p['deploy_ceiling_quote'] == 300
                assert p['free_sell_budget_base'] == 3
                actions = ctrl.determine_executor_actions()
                sell, = [a for a in actions if isinstance(a, CreateExecutorAction)]
                cfg = sell.executor_config
                assert cfg.side == TradeType.SELL
                assert cfg.level_id == 'sell_101'
                assert cfg.amount == 3
                assert cfg.amount * p['reference_price'] == 3 * ctrl.config.reseed_fund_target_quote
                assert len(self._events(ctrl, 'range_ladder_fund_reseeded')) == 1
