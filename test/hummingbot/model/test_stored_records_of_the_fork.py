"""What the fork's build has stored still loads, and a record that cannot be read costs only itself.

The rows are inserted as the plain text and numbers that are in the database file, and not through the classes that
read them. Their fields come from the tests that the fork added and from the model classes.
"""
import json
from decimal import Decimal
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine, text

from hummingbot.client.config.client_config_map import ClientConfigMap, MarketDataCollectionConfigMap
from hummingbot.client.config.config_helpers import ClientConfigAdapter
from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.connector.connector_base import ConnectorBase
from hummingbot.connector.exchange_py_base import ExchangePyBase
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.utils import TradeFillOrderDetails
from hummingbot.core.data_type.common import OrderType, PositionAction, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount, TradeFeeBase
from hummingbot.model.sql_connection_manager import SQLConnectionManager, SQLConnectionType
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator
from hummingbot.strategy_v2.executors.order_executor.data_types import ExecutionStrategy
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType

CONFIG_FILE = "ladder.yml"

FEE = {
    "fee_type": "AddedToCost", "percent": "0", "percent_token": None,
    "flat_fees": [{"token": "USDT", "amount": "0.01"}],
}

BARRIERS = {
    "stop_loss": "0.03", "take_profit": "0.02", "time_limit": 2700,
    "trailing_stop": {"activation_price": "0.015", "trailing_delta": "0.003"},
    "open_order_type": 2, "take_profit_order_type": 2, "stop_loss_order_type": 1, "time_limit_order_type": 1,
}


def a_config(executor_type, **fields):
    return {"id": executor_type, "type": executor_type, "timestamp": 1760000000.0, "controller_id": "ladder", **fields}


ON_ONE_MARKET = {"connector_name": "nonkyc", "trading_pair": "XMR-USDT"}
ON_TWO_MARKETS = {
    "buying_market": {"connector_name": "nonkyc", "trading_pair": "XMR-USDT"},
    "selling_market": {"connector_name": "mexc", "trading_pair": "XMR-USDT"},
}

ORDER_CONFIG = a_config(
    "order_executor", **ON_ONE_MARKET, side=1, amount="0.5", position_action="OPEN", price="150.25",
    chaser_config=None, execution_strategy="LIMIT_MAKER", leverage=1, level_id="buy_0")
POSITION_CONFIG = a_config(
    "position_executor", **ON_ONE_MARKET, side=2, entry_price="151", amount="1", triple_barrier_config=BARRIERS,
    leverage=1, activation_bounds=None, level_id="sell_0")
GRID_CONFIG = a_config(
    "grid_executor", **ON_ONE_MARKET, start_price="140", end_price="160", limit_price="130", side=1,
    total_amount_quote="100", min_spread_between_orders="0.0005", min_order_amount_quote="5", max_open_orders=5,
    max_orders_per_batch=None, order_frequency=0, activation_bounds=None, safe_extra_spread="0.0001",
    triple_barrier_config=BARRIERS, leverage=1, level_id=None, deduct_base_fees=False, keep_position=False,
    coerce_tp_to_step=False)
DCA_CONFIG = a_config(
    "dca_executor", **ON_ONE_MARKET, side=1, leverage=1, amounts_quote=["50", "75"], prices=["150", "145"],
    take_profit="0.02", stop_loss="0.05", trailing_stop=None, time_limit=3600, mode="MAKER", activation_bounds=None,
    level_id=None)
TWAP_CONFIG = a_config(
    "twap_executor", **ON_ONE_MARKET, side=1, leverage=1, total_amount_quote="100", total_duration=60,
    order_interval=15, mode="TAKER", limit_order_buffer=None, order_resubmission_time=None)
XEMM_CONFIG = a_config(
    "xemm_executor", **ON_TWO_MARKETS, maker_side=1, order_amount="1", min_profitability="0.001",
    target_profitability="0.002", max_profitability="0.003")
ARBITRAGE_CONFIG = a_config(
    "arbitrage_executor", **ON_TWO_MARKETS, order_amount="1", min_profitability="0.01", gas_conversion_price=None)
# The fork's build had no lp_provider yet.
LP_CONFIG = a_config(
    "lp_executor", connector_name="meteora/clmm", trading_pair="SOL-USDC", pool_address="pool123", lower_price="140",
    upper_price="160", quote_amount="50", side=1)


def a_saved_order(**fields):
    """
    An order as InFlightOrder.to_json writes it, for a held position and for the orders that were still open. Its one
    fill is the fill of this order: it has the same identifiers, price and amounts.
    """
    order = {
        "client_order_id": "HBOT-1", "exchange_order_id": "E-1", "trading_pair": "XMR-USDT",
        "order_type": "LIMIT_MAKER", "trade_type": "BUY", "price": "150.25", "amount": "0.5",
        "executed_amount_base": "0.5", "executed_amount_quote": "75.125", "last_state": "5", "leverage": "1",
        "position": "OPEN", "creation_timestamp": 1760000001.0, "last_update_timestamp": 1760000030.5,
        "cumulative_fee_paid_base": 0.0, "cumulative_fee_paid_quote": 0.01, "controller_id": "ladder",
        "executor_id": "order_executor", "level_id": "buy_0", "bot_run_id": "run-1", "fill_sources": {"T-1": "ws"},
        **fields,
    }
    order.setdefault("order_fills", {"T-1": {
        "trade_id": "T-1", "client_order_id": order["client_order_id"],
        "exchange_order_id": order["exchange_order_id"], "trading_pair": order["trading_pair"],
        "fill_timestamp": 1760000030.0, "fill_price": order["price"],
        "fill_base_amount": order["executed_amount_base"], "fill_quote_amount": order["executed_amount_quote"],
        "fee": FEE, "is_taker": False, "received_timestamp_ms": 1760000030100, "source_channel": "ws"}})
    return order


HELD_ORDER_INFO = {
    "side": 1, "level_id": "buy_0", "current_retries": 0, "max_retries": 10, "order_id": "HBOT-1",
    "order_last_update": 1760000030.5, "held_position_orders": [a_saved_order()], "filled_amount_base": "0.5",
    "filled_amount_quote": "75.125", "cum_fees_quote": "0.01",
}
# The ladder places plain LIMIT orders on an exchange that has no LIMIT_MAKER.
SELL_CONFIG = {
    **ORDER_CONFIG, "id": "sell_executor", "side": 2, "amount": "0.08", "price": "346.5",
    "execution_strategy": "LIMIT", "level_id": "sell_0"}
SELL_INFO = {
    **HELD_ORDER_INFO, "side": 2, "level_id": "sell_0", "order_id": "HBOT-6", "filled_amount_base": "0.08",
    "filled_amount_quote": "27.72",
    "held_position_orders": [a_saved_order(
        client_order_id="HBOT-6", exchange_order_id="E-6", order_type="LIMIT", trade_type="SELL", price="346.5",
        amount="0.08", executed_amount_base="0.08", executed_amount_quote="27.72", executor_id="sell_executor",
        level_id="sell_0")],
}
POSITION_INFO = {
    "level_id": "sell_0", "current_position_average_price": "151", "side": 2, "current_retries": 0, "max_retries": 10,
    "close_price": "149.7", "open_order_last_update": 1760000030.5, "order_ids": ["HBOT-4", "HBOT-5"],
    "held_position_orders": [], "terminal_failure_reason": None,
}


class StoredRecordsTestCase(IsolatedAsyncioWrapperTestCase):
    def setUp(self):
        super().setUp()
        shared_instance = patch.object(MarketsRecorder, "_shared_instance", None)
        shared_instance.start()
        self.addCleanup(shared_instance.stop)
        engine = create_engine("sqlite:///:memory:")
        with patch("hummingbot.model.sql_connection_manager.create_engine", return_value=engine):
            self.manager = SQLConnectionManager(
                ClientConfigAdapter(ClientConfigMap()), SQLConnectionType.TRADE_FILLS, db_name="stored_records")
        self.addCleanup(self.manager.engine.dispose)

    def insert(self, table, **columns):
        names, values = ", ".join(columns), ", ".join(f":{name}" for name in columns)
        with self.manager.engine.begin() as connection:
            connection.execute(text(f'INSERT INTO "{table}" ({names}) VALUES ({values})'), columns)

    def insert_executor(self, config, custom_info=None, **columns):
        self.insert("Executors", **{**dict(
            id=config["id"], timestamp=config["timestamp"], type=config["type"], close_type=9,
            close_timestamp=1760000060, status=4, config=json.dumps(config), net_pnl_pct=0.0, net_pnl_quote=0.0,
            cum_fees_quote=0.0, filled_amount_quote=0.0, is_active=0, is_trading=0,
            custom_info=json.dumps(custom_info or {}), controller_id=config["controller_id"]), **columns})

    def insert_held_and_closed(self):
        """An order executor that holds what it bought, the position that has it, and a closed position executor."""
        self.insert_executor(ORDER_CONFIG, HELD_ORDER_INFO, close_type=10)
        self.insert(
            "Position", id="position-1", controller_id="ladder", connector_name="nonkyc", side="BUY",
            trading_pair="XMR-USDT", timestamp=1760000060000, volume_traded_quote=75125000, amount=500000,
            breakeven_price=150250000, unrealized_pnl_quote=-250000, realized_pnl_quote=0, cum_fees_quote=10000)
        self.insert_executor(
            POSITION_CONFIG, POSITION_INFO, close_type=3, close_timestamp=1760000060.25, net_pnl_pct=0.00828,
            net_pnl_quote=1.25, cum_fees_quote=0.05, filled_amount_quote=151.0)

    def a_recorder(self, *markets):
        return MarketsRecorder(
            sql=self.manager, markets=list(markets), config_file_path=CONFIG_FILE, strategy_name="v2_with_controllers",
            market_data_collection=MarketDataCollectionConfigMap(market_data_collection_enabled=False))

    @staticmethod
    def a_market():
        market = MagicMock(spec=ExchangePyBase)
        market.display_name = "nonkyc"
        return market

    def assert_the_bot_starts_with_what_it_had(self):
        strategy = MagicMock(spec=StrategyV2Base)
        strategy.controllers = {"ladder": MagicMock()}
        strategy.markets = {"nonkyc": {"XMR-USDT"}}
        strategy.market_data_provider = MagicMock()
        strategy.market_data_provider.get_price_by_type.return_value = Decimal("160.25")

        report = ExecutorOrchestrator(strategy=strategy).generate_performance_report("ladder")

        # The held executor counts through its position: bought 0.5 at 150.25, which is worth 160.25 now.
        self.assertAlmostEqual(Decimal("226.125"), report.volume_traded)
        self.assertAlmostEqual(Decimal("0.06"), report.cum_fees_quote)
        self.assertAlmostEqual(Decimal("1.24"), report.realized_pnl_quote)
        self.assertAlmostEqual(Decimal("5"), report.unrealized_pnl_quote)
        self.assertEqual({CloseType.POSITION_HOLD: 1, CloseType.TAKE_PROFIT: 1}, report.close_type_counts)
        position, = report.positions_summary
        self.assertEqual((TradeType.BUY, Decimal("0.5"), Decimal("150.25")),
                         (position.side, position.amount, position.breakeven_price))


class TestRecordsOfTheFork(StoredRecordsTestCase):
    def assert_config(self, stored, config):
        """Every stored field has the value it was stored with. The class may have more fields by now."""
        loaded = json.loads(config.model_dump_json())
        self.assertEqual(stored, {name: loaded.get(name, "the field is missing") for name in stored})

    def test_an_order_executor_and_a_position_executor(self):
        self.insert_held_and_closed()

        loaded = {info.id: info for info in self.a_recorder().get_all_executors()}

        self.assertEqual({"order_executor", "position_executor"}, set(loaded))
        held, closed = loaded["order_executor"], loaded["position_executor"]
        self.assert_config(ORDER_CONFIG, held.config)
        self.assertEqual(HELD_ORDER_INFO, held.custom_info)
        self.assertEqual(
            (CloseType.POSITION_HOLD, RunnableStatus.TERMINATED, "ladder", 1760000000.0, 1760000060, False, False),
            (held.close_type, held.status, held.controller_id, held.timestamp, held.close_timestamp, held.is_active,
             held.is_trading))
        # The fields that the merge added are for swaps only. They take their defaults.
        self.assertEqual(
            (Decimal("0.05"), Decimal("5"), Decimal("5")),
            (held.config.slippage_pct, held.config.slippage_multiplier, held.config.max_slippage_pct))

        self.assert_config(POSITION_CONFIG, closed.config)
        self.assertEqual(POSITION_INFO, closed.custom_info)
        self.assertEqual((CloseType.TAKE_PROFIT, 1760000060.25), (closed.close_type, closed.close_timestamp))
        self.assertEqual(
            [0.00828, 1.25, 0.05, 151.0],
            [float(value) for value in (
                closed.net_pnl_pct, closed.net_pnl_quote, closed.cum_fees_quote, closed.filled_amount_quote)])

    def test_a_sell_order_of_the_ladder(self):
        self.insert_executor(SELL_CONFIG, SELL_INFO, close_type=10)

        info, = self.a_recorder().get_executors_by_controller("ladder")

        self.assert_config(SELL_CONFIG, info.config)
        self.assertEqual(
            (ExecutionStrategy.LIMIT, TradeType.SELL, Decimal("346.5"), Decimal("0.08"), "sell_0"),
            (info.config.execution_strategy, info.config.side, info.config.price, info.config.amount,
             info.config.level_id))
        self.assertEqual(CloseType.POSITION_HOLD, info.close_type)
        self.assertEqual(SELL_INFO, info.custom_info)

    def test_every_type_of_executor(self):
        chaser = {"distance": "0.001", "refresh_threshold": "0.0005"}
        configs = [
            ORDER_CONFIG,
            {**ORDER_CONFIG, "id": "market order", "execution_strategy": "MARKET", "price": None, "level_id": None},
            {**ORDER_CONFIG, "id": "chaser", "execution_strategy": "LIMIT_CHASER", "price": None,
             "chaser_config": chaser},
            POSITION_CONFIG,
            {**POSITION_CONFIG, "id": "no barriers", "entry_price": None, "triple_barrier_config": {
                **BARRIERS, "stop_loss": None, "take_profit": None, "time_limit": None, "trailing_stop": None}},
            GRID_CONFIG, DCA_CONFIG, TWAP_CONFIG, XEMM_CONFIG, ARBITRAGE_CONFIG,
        ]
        for config in configs:
            self.insert_executor(config)

        loaded = {info.id: info.config for info in self.a_recorder().get_executors_by_controller("ladder")}

        for config in configs:
            with self.subTest(executor=config["id"]):
                self.assertIn(config["id"], loaded)
                self.assert_config(config, loaded[config["id"]])

    def test_an_executor_that_had_not_ended(self):
        self.insert_executor(
            ORDER_CONFIG, {**HELD_ORDER_INFO, "held_position_orders": []}, close_type=None, close_timestamp=None,
            status=2, is_active=1)

        info, = self.a_recorder().get_all_executors()

        self.assertEqual((None, None, RunnableStatus.RUNNING, True),
                         (info.close_type, info.close_timestamp, info.status, info.is_active))

    def test_a_position(self):
        self.insert_held_and_closed()
        recorder = self.a_recorder()

        for positions in (recorder.get_all_positions(), recorder.get_positions_by_controller("ladder"),
                          recorder.get_positions_by_ids(["position-1"])):
            position, = positions
            self.assertEqual(
                ("position-1", "ladder", "nonkyc", "BUY", "XMR-USDT", 1760000060000),
                (position.id, position.controller_id, position.connector_name, position.side, position.trading_pair,
                 position.timestamp))
            self.assertEqual(
                [Decimal(value) for value in ("75.125", "0.5", "150.25", "-0.25", "0", "0.01")],
                [position.volume_traded_quote, position.amount, position.breakeven_price,
                 position.unrealized_pnl_quote, position.realized_pnl_quote, position.cum_fees_quote])

    def test_orders_and_fills(self):
        """The second order and its fill are from before the columns for their origin existed."""
        origin = dict(controller_id="ladder", executor_id="order_executor", bot_run_id="run-1", level_id="buy_0")
        common = dict(
            config_file_path=CONFIG_FILE, strategy="v2_with_controllers", market="nonkyc", symbol="XMR-USDT",
            base_asset="XMR", quote_asset="USDT", order_type="LIMIT_MAKER", leverage=1)
        order = dict(
            **common, amount=500000, price=150250000, last_status="BuyOrderCompleted",
            last_update_timestamp=1760000030500, position="OPEN")
        fill = dict(
            **common, trade_type="BUY", amount=500000, price=150250000, trade_fee=json.dumps(FEE), position="OPEN")
        self.insert("Order", **order, **origin, id="HBOT-1", exchange_order_id="E-1", trade_type="BUY",
                    creation_timestamp=1760000001000)
        self.insert("Order", **order, id="HBOT-0", exchange_order_id="E-0", creation_timestamp=1760000000000)
        self.insert("TradeFill", **fill, **origin, order_id="HBOT-1", exchange_trade_id="T-1",
                    timestamp=1760000030000, trade_fee_in_quote=10000, exchange_order_id="E-1",
                    exchange_timestamp_ms=1760000030000, received_timestamp_ms=1760000030100, source_channel="ws",
                    liquidity_role="maker")
        self.insert("TradeFill", **fill, order_id="HBOT-0", exchange_trade_id="T-0", timestamp=1760000000500)
        market = self.a_market()

        recorder = self.a_recorder(market)

        # The connector gets them when the bot starts, and does not record the same fill again.
        market.add_trade_fills_from_market_recorder.assert_called_once_with({
            TradeFillOrderDetails("nonkyc", "T-1", "XMR-USDT"), TradeFillOrderDetails("nonkyc", "T-0", "XMR-USDT")})
        market.add_exchange_order_ids_from_market_recorder.assert_called_once_with({"E-1": "HBOT-1", "E-0": "HBOT-0"})

        old_order, new_order = recorder.get_orders_for_config_and_market(CONFIG_FILE, market)
        new_fill, old_fill = recorder.get_trades_for_config(CONFIG_FILE)
        self.assertEqual(("HBOT-0", "HBOT-1", "T-0", "T-1"),
                         (old_order.id, new_order.id, old_fill.exchange_trade_id, new_fill.exchange_trade_id))
        for row in (old_order, new_order, old_fill, new_fill):
            self.assertEqual((Decimal("0.5"), Decimal("150.25"), "LIMIT_MAKER", "OPEN", 1),
                             (row.amount, row.price, row.order_type, row.position, row.leverage))
        for row in (new_order, new_fill):
            self.assertEqual(("ladder", "order_executor", "run-1", "buy_0"),
                             (row.controller_id, row.executor_id, row.bot_run_id, row.level_id))
        for row in (old_order, old_fill):
            self.assertEqual((None, None, None, None),
                             (row.controller_id, row.executor_id, row.bot_run_id, row.level_id))
        self.assertEqual((None, "BUY"), (old_order.trade_type, new_order.trade_type))
        self.assertEqual((None, Decimal("0.01")), (old_fill.trade_fee_in_quote, new_fill.trade_fee_in_quote))
        self.assertEqual(
            ("E-1", 1760000030000, 1760000030100, "ws", "maker"),
            (new_fill.exchange_order_id, new_fill.exchange_timestamp_ms, new_fill.received_timestamp_ms,
             new_fill.source_channel, new_fill.liquidity_role))
        for row in (old_fill, new_fill):
            self.assertEqual(AddedToCostTradeFee(flat_fees=[TokenAmount("USDT", Decimal("0.01"))]),
                             TradeFeeBase.from_json(row.trade_fee))

    def test_the_connector_knows_every_order_that_can_still_fill(self):
        """
        It records a fill that it has missed only for an order it knows. Of the orders that have ended it gets the 2,000
        that changed last. "just cancelled" is one of the oldest, and "resting" is older than all and has not ended.
        """
        def insert_order(name, created, changed, last_status="OrderCancelled", **columns):
            self.insert("Order", **{**dict(
                id=name, exchange_order_id=f"E-{name}", config_file_path=CONFIG_FILE, strategy="v2_with_controllers",
                market="ConnectorBase", symbol="XMR-USDT", base_asset="XMR", quote_asset="USDT",
                creation_timestamp=created, last_update_timestamp=changed, last_status=last_status,
                order_type="LIMIT", amount=500000, price=150250000, leverage=1), **columns})

        insert_order("resting", 1, 1, last_status="SellOrderCreated")
        insert_order("just cancelled", 2, 9000)
        insert_order("forgotten", 3, 3)
        for number in range(1999):
            insert_order(f"HBOT-{number}", 10 + number, 10 + number)
        insert_order("never acknowledged", 9001, 9001, exchange_order_id=None)
        insert_order("of another market", 9002, 9002, market="mexc")
        insert_order("of another configuration", 9003, 9003, config_file_path="other.yml")
        self.insert("TradeFill", config_file_path=CONFIG_FILE, strategy="v2_with_controllers", market="ConnectorBase",
                    symbol="XMR-USDT", base_asset="XMR", quote_asset="USDT", timestamp=9000, order_id="HBOT-1998",
                    trade_type="SELL", order_type="LIMIT", price=150250000, amount=500000, leverage=1,
                    trade_fee=json.dumps(FEE), exchange_trade_id="T-recorded")

        at_the_start, added_later = ConnectorBase(), ConnectorBase()
        self.a_recorder(at_the_start)
        self.a_recorder().add_market(added_later)

        for connector in (at_the_start, added_later):
            def is_new(name, trade_id="T-missed"):
                return connector.is_confirmed_new_order_filled_event(trade_id, f"E-{name}", "XMR-USDT")

            for name in ("resting", "just cancelled", "HBOT-0", "HBOT-1998"):
                self.assertTrue(is_new(name), name)
            for name in ("forgotten", "never acknowledged", "of another market", "of another configuration"):
                self.assertFalse(is_new(name), name)
            self.assertFalse(is_new("HBOT-1998", trade_id="T-recorded"))

    def test_the_orders_that_were_still_tracked(self):
        """One was partly filled, and one was lost: it is saved as failed, and the connector still looks for it."""
        states = {
            "HBOT-2": a_saved_order(client_order_id="HBOT-2", exchange_order_id="E-2", amount="1", last_state="4"),
            "HBOT-3": a_saved_order(
                client_order_id="HBOT-3", exchange_order_id="E-3", executed_amount_base="0",
                executed_amount_quote="0", last_state="6", order_fills={}, fill_sources={},
                cumulative_fee_paid_quote=0.0),
        }
        self.insert("MarketState", config_file_path=CONFIG_FILE, market="nonkyc", timestamp=1760000060000,
                    saved_state=json.dumps(states))
        market = self.a_market()
        tracker = ClientOrderTracker(connector=market)
        market.restore_tracking_states.side_effect = tracker.restore_tracking_states

        self.a_recorder().restore_market_states(CONFIG_FILE, market)

        self.assertEqual((["HBOT-2"], ["HBOT-3"]), (list(tracker.active_orders), list(tracker.lost_orders)))
        order = tracker.active_orders["HBOT-2"]
        self.assertEqual(
            ("E-2", OrderType.LIMIT_MAKER, TradeType.BUY, OrderState.PARTIALLY_FILLED, PositionAction.OPEN),
            (order.exchange_order_id, order.order_type, order.trade_type, order.current_state, order.position))
        self.assertEqual(
            [Decimal(value) for value in ("150.25", "1", "0.5", "75.125")],
            [order.price, order.amount, order.executed_amount_base, order.executed_amount_quote])
        self.assertEqual(
            ("ladder", "order_executor", "buy_0", "run-1", {"T-1": "ws"}),
            (order.controller_id, order.executor_id, order.level_id, order.bot_run_id, order.fill_sources))
        fill = order.order_fills["T-1"]
        self.assertEqual(
            ("T-1", "HBOT-2", "E-2", "XMR-USDT", 1760000030.0, 1760000030100, False, "ws"),
            (fill.trade_id, fill.client_order_id, fill.exchange_order_id, fill.trading_pair, fill.fill_timestamp,
             fill.received_timestamp_ms, fill.is_taker, fill.source_channel))
        self.assertEqual([Decimal(value) for value in ("150.25", "0.5", "75.125")],
                         [fill.fill_price, fill.fill_base_amount, fill.fill_quote_amount])
        self.assertEqual(AddedToCostTradeFee(flat_fees=[TokenAmount("USDT", Decimal("0.01"))]), fill.fee)

    def test_the_bot_starts_with_them(self):
        self.insert_held_and_closed()
        self.a_recorder()

        self.assert_the_bot_starts_with_what_it_had()


class TestARecordThatCannotBeRead(StoredRecordsTestCase):
    REJECTED = [
        ({**ORDER_CONFIG, "amount": "0"}, "amount (0) must be greater than 0"),
        ({**ORDER_CONFIG, "price": "0"}, "price (0) must be greater than 0"),
        ({**POSITION_CONFIG, "triple_barrier_config": {**BARRIERS, "stop_loss": "0"}},
         "triple_barrier_config.stop_loss (0) must be greater than 0"),
        (LP_CONFIG, "config.lp_executor.lp_provider: Field required"),
        ({**ORDER_CONFIG, "type": "retired_executor"}, "retired_executor"),
    ]

    def setUp(self):
        super().setUp()
        self.reasons = {}
        # The rejected rows come first, so the others are only loaded if the loading goes on after an error.
        for number, (config, reason) in enumerate(self.REJECTED):
            row_id = f"rejected-{number}"
            self.reasons[row_id] = reason
            self.insert_executor({**config, "id": row_id}, close_type=8, net_pnl_quote=-1.5, cum_fees_quote=0.25,
                                 filled_amount_quote=100.5)
        self.reasons["rejected-close-type"] = "99 is not a valid CloseType"
        self.insert_executor({**ORDER_CONFIG, "id": "rejected-close-type"}, close_type=99, net_pnl_quote=-1.5,
                             cum_fees_quote=0.25, filled_amount_quote=100.5)
        self.insert_held_and_closed()
        self.recorder = self.a_recorder()

    def test_is_set_aside_with_a_log_line(self):
        for load in (self.recorder.get_all_executors, lambda: self.recorder.get_executors_by_controller("ladder")):
            with self.assertLogs(MarketsRecorder.logger(), level="ERROR") as logs:
                loaded = load()

            self.assertEqual({"order_executor", "position_executor"}, {info.id for info in loaded})
            self.assertEqual(len(self.reasons), len(logs.records))
            for row_id, reason in self.reasons.items():
                with self.subTest(reason=reason):
                    line, = [record.getMessage() for record in logs.records
                             if f"executor {row_id} cannot be read" in record.getMessage()]
                    self.assertIn(reason, line)
                    self.assertIn("controller ladder", line)
                    self.assertIn("profit -1.5, fees 0.25, volume 100.5", line)

        self.assertEqual(set(self.reasons), {row.id for row in self.recorder.get_executors_by_ids(list(self.reasons))})

    def test_does_not_keep_the_bot_from_starting(self):
        with self.assertLogs(MarketsRecorder.logger(), level="ERROR") as logs:
            self.assert_the_bot_starts_with_what_it_had()

        self.assertEqual(len(self.reasons), len(logs.records))
