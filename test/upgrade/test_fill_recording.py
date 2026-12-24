"""What the recorder writes for a fill: its fee in the quote asset, its two times and its liquidity role.

Every case takes the path a real fill takes. A trade update reaches the order tracker, the connector
raises the event, and the recorder writes the row, here to an in-memory database.
"""

import copy
import csv
import json
import tempfile
import time
import unittest
from decimal import Decimal
from functools import partial
from pathlib import Path
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from unittest.mock import patch

from sqlalchemy import create_engine

from hummingbot.client.config.client_config_map import ClientConfigMap, MarketDataCollectionConfigMap
from hummingbot.client.config.config_helpers import ClientConfigAdapter
from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.connector.connector_base import ConnectorBase
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, TradeUpdate
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount
from hummingbot.core.event.events import (
    BuyOrderCreatedEvent,
    MarketEvent,
    OrderFilledEvent,
    RangePositionLiquidityAddedEvent,
    RangePositionLiquidityRemovedEvent,
)
from hummingbot.core.rate_oracle.rate_oracle import RateOracle
from hummingbot.model.market_state import MarketState
from hummingbot.model.range_position_update import RangePositionUpdate
from hummingbot.model.sql_connection_manager import SQLConnectionManager, SQLConnectionType
from hummingbot.model.trade_fill import TradeFill

CONFIG_FILE = "fills.yml"
PAIR = "COINALPHA-USDT"
ORDER_ID = "OID-1"
CREATED = 1640001110.0
FILLED_ON_EXCHANGE = 1640001112.223
RECEIVED_MS = 1640001113500


def flat_fee(token, amount):
    return AddedToCostTradeFee(flat_fees=[TokenAmount(token=token, amount=Decimal(amount))])


class TrackingConnector(ConnectorBase):
    """A connector with a real order tracker, whose orders are saved and restored as ExchangePyBase does it."""

    def __init__(self):
        super().__init__()
        self._order_tracker = ClientOrderTracker(connector=self)

    @property
    def name(self):
        return "test_connector"

    @property
    def tracking_states(self):
        return {key: order.to_json() for key, order in self._order_tracker.all_updatable_orders.items()}

    def restore_tracking_states(self, saved_states):
        self._order_tracker.restore_tracking_states(tracking_states=saved_states)


class FillRecordingTestCase(IsolatedAsyncioWrapperTestCase):
    def setUp(self):
        super().setUp()
        # An oracle of our own: it knows the traded pair and nothing else until a test adds a rate.
        self.oracle = RateOracle()
        self.oracle.set_price(PAIR, Decimal("2.5"))
        for target, name, value in ((RateOracle, "_shared_instance", self.oracle),
                                    (MarketsRecorder, "_shared_instance", None)):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        # PostgreSQL refuses NaN and Infinity in a JSON column and SQLite does not. The serializer refuses them here.
        engine = create_engine("sqlite:///:memory:", json_serializer=partial(json.dumps, allow_nan=False))
        with patch("hummingbot.model.sql_connection_manager.create_engine", return_value=engine):
            self.manager = SQLConnectionManager(
                ClientConfigAdapter(ClientConfigMap()), SQLConnectionType.TRADE_FILLS, db_name="fill_recording")
        self.addCleanup(self.manager.engine.dispose)

        self.connector = TrackingConnector()
        self.connector._set_current_timestamp(1640001114.0)
        self.recorder = MarketsRecorder(
            sql=self.manager,
            markets=[self.connector],
            config_file_path=CONFIG_FILE,
            strategy_name="test_strategy",
            market_data_collection=MarketDataCollectionConfigMap(market_data_collection_enabled=False),
        )
        self.recorder.start()
        self.addCleanup(self.recorder.stop)

    def open_order(self):
        order = InFlightOrder(
            client_order_id=ORDER_ID, exchange_order_id="EX-1", trading_pair=PAIR, order_type=OrderType.LIMIT,
            trade_type=TradeType.BUY, amount=Decimal("10"), price=Decimal("2.5"), creation_timestamp=CREATED,
            initial_state=OrderState.OPEN)
        order.controller_id = "ladder-1"
        self.connector._order_tracker.start_tracking_order(order)
        self.connector.trigger_event(MarketEvent.BuyOrderCreated, BuyOrderCreatedEvent(
            timestamp=CREATED, type=OrderType.LIMIT, trading_pair=PAIR, amount=order.amount, price=order.price,
            order_id=ORDER_ID, creation_timestamp=CREATED, exchange_order_id="EX-1"))

    def receive_fill(self, fee, trade_id="T1", **changes):
        """Passes a fill of 4 COINALPHA at 2.5 USDT to the order tracker and returns the trade update."""
        trade_update = TradeUpdate(
            trade_id=trade_id, client_order_id=ORDER_ID, exchange_order_id="EX-1", trading_pair=PAIR,
            fill_timestamp=FILLED_ON_EXCHANGE, fill_price=Decimal("2.5"), fill_base_amount=Decimal("4"),
            fill_quote_amount=Decimal("10"), fee=fee, received_timestamp_ms=RECEIVED_MS, source_channel="ws",
        )._replace(**changes)
        self.connector._order_tracker.process_trade_update(trade_update)
        return trade_update

    def recorded_fill(self, trade_id="T1"):
        with self.manager.get_new_session() as session:
            return session.query(TradeFill).filter(TradeFill.exchange_trade_id == trade_id).one()


class TestFeeInQuote(FillRecordingTestCase):
    def setUp(self):
        super().setUp()
        self.open_order()

    def assert_recorded(self, expected, fee):
        # Taken before the fill is delivered: the recorder gets this same object and could change it.
        expected_json = fee.to_json()
        self.receive_fill(fee)
        fill = self.recorded_fill()
        self.assertEqual(expected, fill.trade_fee_in_quote)
        self.assertEqual(expected_json, fill.trade_fee)

    def assert_recorded_as_unavailable(self, fee):
        with self.assertLogs("hummingbot.connector.markets_recorder", level="ERROR") as logs:
            self.assert_recorded(None, fee)
        self.assertIn("stored in the DB as unavailable", logs.output[0])

    def test_percentage_fee(self):
        self.assert_recorded(Decimal("0.01"), AddedToCostTradeFee(percent=Decimal("0.001")))

    def test_flat_fee_in_quote(self):
        self.assert_recorded(Decimal("0.02"), flat_fee("USDT", "0.02"))

    def test_flat_fee_in_base_is_converted_at_the_trade_price(self):
        self.oracle.set_price(PAIR, Decimal("99"))
        self.assert_recorded(Decimal("0.25"), flat_fee("COINALPHA", "0.1"))

    def test_fee_in_a_third_asset_with_a_rate(self):
        self.oracle.set_price("BNB-USDT", Decimal("300"))
        self.assert_recorded(Decimal("0.3"), flat_fee("BNB", "0.001"))

    def test_fee_in_a_third_asset_without_a_rate_is_unavailable(self):
        self.assert_recorded_as_unavailable(flat_fee("BNB", "0.001"))

    def test_the_part_that_can_be_converted_is_not_recorded_as_the_whole_fee(self):
        self.assert_recorded_as_unavailable(AddedToCostTradeFee(
            percent=Decimal("0.001"), flat_fees=[TokenAmount(token="BNB", amount=Decimal("0.001"))]))

    def test_a_rate_that_gives_an_unusable_fee_does_not_lose_the_fill(self):
        # The column cannot hold these values: writing one would fail and take the fill with it.
        for trade_id, rate in (("T1", "Infinity"), ("T2", "NaN"), ("T3", "1E+30"), ("T4", "1E+400")):
            with self.subTest(rate=rate):
                self.oracle.set_price("BNB-USDT", Decimal(rate))
                self.receive_fill(flat_fee("BNB", "0.001"), trade_id=trade_id)
                self.assertIsNone(self.recorded_fill(trade_id).trade_fee_in_quote)

    def saved_order(self):
        """The order as it is saved in the same transaction as the fill, with its own totals of the fees."""
        with self.manager.get_new_session() as session:
            return session.query(MarketState).one().saved_state[ORDER_ID]

    def test_an_infinite_fee_is_null_in_the_saved_order(self):
        self.oracle.set_price("BNB-USDT", Decimal("Infinity"))
        self.receive_fill(flat_fee("BNB", "0.001"))
        self.assertIsNone(self.recorded_fill().trade_fee_in_quote)
        saved = self.saved_order()
        self.assertIsNone(saved["cumulative_fee_paid_quote"])
        self.assertEqual("4", saved["executed_amount_base"])
        self.assertEqual(["T1"], list(saved["order_fills"]))

    def test_a_fee_of_an_infinite_amount_is_null_in_the_saved_order(self):
        self.receive_fill(flat_fee("USDT", "Infinity"))
        self.assertIsNone(self.recorded_fill().trade_fee_in_quote)
        self.assertIsNone(self.saved_order()["cumulative_fee_paid_quote"])

    def test_a_fee_total_with_a_part_that_cannot_be_converted_is_null_in_the_saved_order(self):
        self.receive_fill(flat_fee("USDT", "0.02"), trade_id="T1")
        saved = self.saved_order()
        self.assertEqual(0.02, saved["cumulative_fee_paid_quote"])
        self.assertEqual(0.008, saved["cumulative_fee_paid_base"])

        self.receive_fill(flat_fee("BNB", "0.001"), trade_id="T2")
        saved = self.saved_order()
        self.assertIsNone(saved["cumulative_fee_paid_quote"])
        self.assertIsNone(saved["cumulative_fee_paid_base"])
        self.assertEqual("8", saved["executed_amount_base"])
        self.assertEqual({"T1", "T2"}, set(saved["order_fills"]))

        # The total is worked out again at every save, so it is complete once there is a rate.
        self.oracle.set_price("BNB-USDT", Decimal("300"))
        self.receive_fill(flat_fee("USDT", "0"), trade_id="T3", fill_base_amount=Decimal("1"))
        self.assertAlmostEqual(0.32, self.saved_order()["cumulative_fee_paid_quote"])

    def test_a_charge_of_zero_without_a_rate_does_not_hide_the_fee_total_of_the_saved_order(self):
        self.receive_fill(AddedToCostTradeFee(percent=Decimal("0.001"), flat_fees=[
            TokenAmount(token="BNB", amount=Decimal("0")), TokenAmount(token="USDT", amount=Decimal("0.02"))]))
        self.assertAlmostEqual(0.03, self.saved_order()["cumulative_fee_paid_quote"])

    def test_a_fee_amount_that_cannot_be_compared_does_not_lose_the_fill(self):
        # A signaling NaN raises in every calculation and in every comparison.
        self.assert_recorded_as_unavailable(flat_fee("USDT", "sNaN"))

    def test_a_price_of_zero_for_the_fee_asset_is_unavailable(self):
        self.oracle.set_price("BNB-USDT", Decimal("0"))
        self.assert_recorded_as_unavailable(flat_fee("BNB", "0.001"))

    def test_a_rate_of_zero_is_unavailable(self):
        # Inverting an infinite price would give zero. The oracle answers that it has no rate.
        self.oracle.set_price("USDT-BNB", Decimal("Infinity"))
        self.assertIsNone(self.oracle.get_pair_rate("BNB-USDT"))
        self.assert_recorded_as_unavailable(flat_fee("BNB", "0.001"))

    def test_a_charge_with_a_rate_of_zero_is_not_left_out_of_the_fee(self):
        with patch.object(self.oracle, "get_pair_rate", return_value=Decimal("0")):
            self.assert_recorded_as_unavailable(AddedToCostTradeFee(
                percent=Decimal("0.001"), flat_fees=[TokenAmount(token="BNB", amount=Decimal("0.001"))]))

    def test_a_charge_of_zero_without_a_rate_does_not_hide_the_rest_of_the_fee(self):
        self.assert_recorded(Decimal("0.03"), AddedToCostTradeFee(percent=Decimal("0.001"), flat_fees=[
            TokenAmount(token="BNB", amount=Decimal("0")), TokenAmount(token="USDT", amount=Decimal("0.02"))]))
        self.assertIn({"token": "BNB", "amount": "0"}, self.recorded_fill().trade_fee["flat_fees"])

    def test_a_true_zero_fee_is_zero(self):
        self.assert_recorded(Decimal("0"), AddedToCostTradeFee())

    def test_a_zero_fee_in_an_asset_without_a_rate_is_zero(self):
        with self.assertNoLogs("hummingbot.connector.markets_recorder", level="ERROR"):
            self.assert_recorded(Decimal("0"), flat_fee("BNB", "0"))

    def test_the_csv_export_leaves_an_unavailable_fee_empty(self):
        self.receive_fill(flat_fee("BNB", "0.001"), trade_id="T1")
        self.receive_fill(AddedToCostTradeFee(), trade_id="T2")
        with tempfile.TemporaryDirectory() as folder:
            with patch("hummingbot.connector.markets_recorder.data_path", return_value=folder):
                with self.manager.get_new_session() as session:
                    for fill in session.query(TradeFill).order_by(TradeFill.exchange_trade_id):
                        self.recorder.append_to_csv(fill)
            with open(Path(folder) / "trades_fills.csv", newline="") as file:
                fees = {row["exchange_trade_id"]: row["trade_fee_in_quote"] for row in csv.DictReader(file)}
        self.assertEqual({"T1", "T2"}, set(fees))
        self.assertEqual("", fees["T1"])
        self.assertEqual(Decimal("0"), Decimal(fees["T2"]))


class TestFillTimesAndRole(FillRecordingTestCase):
    def setUp(self):
        super().setUp()
        self.open_order()
        self.fee = flat_fee("USDT", "0.02")

    def restarted_fill(self):
        """The fill as a new connector reads it from the saved market state."""
        connector = TrackingConnector()
        self.recorder.restore_market_states(CONFIG_FILE, connector)
        return connector._order_tracker.fetch_order(ORDER_ID).order_fills["T1"]

    def test_each_time_has_its_own_column(self):
        self.receive_fill(self.fee)
        fill = self.recorded_fill()
        self.assertEqual(1640001112223, fill.exchange_timestamp_ms)
        self.assertEqual(RECEIVED_MS, fill.received_timestamp_ms)

    def test_without_a_receive_time_the_local_clock_is_used(self):
        before = int(time.time() * 1e3)
        self.receive_fill(self.fee, received_timestamp_ms=None)
        fill = self.recorded_fill()
        self.assertEqual(1640001112223, fill.exchange_timestamp_ms)
        self.assertTrue(before <= fill.received_timestamp_ms <= int(time.time() * 1e3))

    def test_a_missing_exchange_time_is_unknown_and_the_other_details_are_kept(self):
        self.receive_fill(self.fee, fill_timestamp=None, is_taker=False)
        fill = self.recorded_fill()
        self.assertIsNone(fill.exchange_timestamp_ms)
        self.assertEqual(RECEIVED_MS, fill.received_timestamp_ms)
        self.assertEqual("maker", fill.liquidity_role)
        self.assertEqual("ladder-1", fill.controller_id)

    def test_an_exchange_time_that_does_not_fit_the_column_is_unknown_and_the_fill_is_kept(self):
        self.receive_fill(self.fee, fill_timestamp=1e16, is_taker=False)
        fill = self.recorded_fill()
        self.assertIsNone(fill.exchange_timestamp_ms)
        self.assertEqual(RECEIVED_MS, fill.received_timestamp_ms)
        self.assertEqual("maker", fill.liquidity_role)
        self.assertEqual("ladder-1", fill.controller_id)

    def test_a_fill_rebuilt_from_the_exchange_history_has_both_times(self):
        # A connector raises this event itself, with the time of the exchange, for a trade the tracker did not process.
        def rebuild_fill(trade_id):
            before = int(time.time() * 1e3)
            self.connector.trigger_event(MarketEvent.OrderFilled, OrderFilledEvent(
                timestamp=FILLED_ON_EXCHANGE, order_id=ORDER_ID, trading_pair=PAIR, trade_type=TradeType.BUY,
                order_type=OrderType.LIMIT, price=Decimal("2.5"), amount=Decimal("4"), trade_fee=self.fee,
                exchange_trade_id=trade_id))
            fill = self.recorded_fill(trade_id)
            self.assertEqual(1640001112223, fill.exchange_timestamp_ms)
            self.assertTrue(before <= fill.received_timestamp_ms <= int(time.time() * 1e3))

        rebuild_fill("T1")
        tracker = self.connector._order_tracker
        tracker.stop_tracking_order(ORDER_ID)
        tracker._cached_orders.clear()
        self.assertEqual({}, tracker.all_fillable_orders)
        rebuild_fill("T2")

    def test_a_rebuilt_fill_with_an_unusable_time_is_kept_and_its_exchange_time_is_unknown(self):
        for trade_id, timestamp in (("T1", 1e16), ("T2", float("inf")), ("T3", float("nan")), ("T4", -1e16)):
            with self.subTest(timestamp=timestamp):
                before = int(time.time() * 1e3)
                self.connector.trigger_event(MarketEvent.OrderFilled, OrderFilledEvent(
                    timestamp=timestamp, order_id=ORDER_ID, trading_pair=PAIR, trade_type=TradeType.BUY,
                    order_type=OrderType.LIMIT, price=Decimal("2.5"), amount=Decimal("4"), trade_fee=self.fee,
                    exchange_trade_id=trade_id))
                fill = self.recorded_fill(trade_id)
                after = int(time.time() * 1e3)
                self.assertIsNone(fill.exchange_timestamp_ms)
                self.assertTrue(before <= fill.timestamp <= after)
                self.assertTrue(before <= fill.received_timestamp_ms <= after)
                self.assertEqual(Decimal("0.02"), fill.trade_fee_in_quote)

    def test_a_maker_fill_survives_a_save_and_a_load(self):
        trade_update = self.receive_fill(self.fee, is_taker=False)
        self.assertEqual("maker", self.recorded_fill().liquidity_role)
        self.assertIs(False, self.restarted_fill().is_taker)
        self.assertEqual(trade_update, self.restarted_fill())

    def test_a_taker_fill_survives_a_save_and_a_load(self):
        trade_update = self.receive_fill(self.fee, is_taker=True)
        self.assertEqual("taker", self.recorded_fill().liquidity_role)
        self.assertEqual(trade_update, self.restarted_fill())

    def test_a_record_of_an_older_build_loads_as_a_taker_fill(self):
        self.receive_fill(self.fee, is_taker=False)
        with self.manager.get_new_session() as session:
            state = session.query(MarketState).one()
            saved = copy.deepcopy(state.saved_state)
            del saved[ORDER_ID]["order_fills"]["T1"]["is_taker"]
            state.saved_state = saved
            session.commit()
        self.assertIs(True, self.restarted_fill().is_taker)


class TestLiquidityPositionFee(FillRecordingTestCase):
    def recorded_fee(self, fee):
        self.connector.trigger_event(MarketEvent.RangePositionLiquidityAdded, RangePositionLiquidityAddedEvent(
            timestamp=CREATED, order_id="range-1", exchange_order_id="tx-1", trading_pair=PAIR,
            lower_price=Decimal("2"), upper_price=Decimal("3"), amount=Decimal("4"), fee_tier="pool",
            creation_timestamp=CREATED, trade_fee=fee, mid_price=Decimal("2.5"), base_amount=Decimal("4"),
            quote_amount=Decimal("10")))
        return self.stored_fee(fee)

    def recorded_removal_fee(self, fee, mid_price):
        """Removes the liquidity as the LP executor does it: without a current price it sends a mid price of zero."""
        self.connector.trigger_event(MarketEvent.RangePositionLiquidityRemoved, RangePositionLiquidityRemovedEvent(
            timestamp=CREATED, order_id="range-1", exchange_order_id="tx-1", trading_pair=PAIR, token_id="0",
            creation_timestamp=CREATED, trade_fee=fee, mid_price=Decimal(mid_price), base_amount=Decimal("4"),
            quote_amount=Decimal("10")))
        return self.stored_fee(fee)

    def stored_fee(self, fee):
        with self.manager.get_new_session() as session:
            update = session.query(RangePositionUpdate).one()
        self.assertEqual(fee.to_json(), update.trade_fee)
        return update.trade_fee_in_quote

    def test_a_fee_with_a_rate(self):
        self.oracle.set_price("SOL-USDT", Decimal("100"))
        self.assertAlmostEqual(0.001, self.recorded_fee(flat_fee("SOL", "0.00001")))

    def test_a_fee_without_a_rate_is_unavailable(self):
        self.assertIsNone(self.recorded_fee(flat_fee("SOL", "0.00001")))

    def test_a_zero_fee_without_a_rate_is_zero(self):
        # The LP executor reports this for a position that was already closed on the chain.
        self.assertEqual(0, self.recorded_fee(flat_fee("SOL", "0")))

    def test_a_fee_in_base_is_converted_at_the_mid_price(self):
        self.assertAlmostEqual(0.25, self.recorded_removal_fee(flat_fee("COINALPHA", "0.1"), mid_price="2.5"))

    def test_a_fee_in_base_without_a_mid_price_is_unavailable(self):
        self.assertIsNone(self.recorded_removal_fee(flat_fee("COINALPHA", "0.1"), mid_price="0"))

    def test_a_zero_fee_in_base_without_a_mid_price_is_zero(self):
        self.assertEqual(0, self.recorded_removal_fee(flat_fee("COINALPHA", "0"), mid_price="0"))

    def test_a_fee_in_quote_needs_no_mid_price(self):
        self.assertAlmostEqual(0.02, self.recorded_removal_fee(flat_fee("USDT", "0.02"), mid_price="0"))

    def test_a_fee_that_only_the_fill_table_cannot_hold_is_kept(self):
        self.assertEqual(1e13, self.recorded_fee(flat_fee("USDT", "10000000000000")))

    def test_a_fee_that_is_too_large_for_a_float_is_unavailable(self):
        self.assertIsNone(self.recorded_fee(flat_fee("USDT", "1E+400")))


if __name__ == "__main__":
    unittest.main()
