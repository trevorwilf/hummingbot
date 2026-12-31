"""Order identity survives asynchronous creation and later fill/status recording."""
from decimal import Decimal
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from hummingbot.client.config.client_config_map import MarketDataCollectionConfigMap
from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, TradeUpdate
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
from hummingbot.core.event.events import BuyOrderCreatedEvent, MarketEvent, OrderCancelledEvent, OrderFilledEvent
from hummingbot.model import HummingbotBase
from hummingbot.model.order import Order
from hummingbot.model.order_status import OrderStatus
from hummingbot.model.trade_fill import TradeFill


class MarketsRecorderExchangeOrderIdTests(IsolatedAsyncioWrapperTestCase):
    def setUp(self):
        super().setUp()
        self.engine = create_engine("sqlite:///:memory:")
        HummingbotBase.metadata.create_all(self.engine)
        self.addCleanup(self.engine.dispose)
        self.manager = SimpleNamespace(get_new_session=lambda: Session(bind=self.engine))
        self.market = SimpleNamespace(
            display_name="kraken", tracking_states={},
            _order_tracker=SimpleNamespace(all_orders={}, _lost_orders={}),
            add_trade_fills_from_market_recorder=MagicMock(),
            add_exchange_order_ids_from_market_recorder=MagicMock(),
            get_order_book=MagicMock(return_value=None),
        )
        shared = patch.object(MarketsRecorder, "_shared_instance", None)
        shared.start()
        self.addCleanup(shared.stop)
        self._start_recorder()

    def _start_recorder(self):
        self.recorder = MarketsRecorder(
            sql=self.manager, markets=[self.market], config_file_path="identity-test.yml",
            strategy_name="test", market_data_collection=MarketDataCollectionConfigMap(
                market_data_collection_enabled=False))
        self.recorder._lifecycle_writer = MagicMock()

    def _create(self, client_id="OID1", exchange_id=None):
        event = BuyOrderCreatedEvent(
            timestamp=1, type=OrderType.LIMIT, trading_pair="XPL-USD", amount=Decimal("10"),
            price=Decimal("0.1"), order_id=client_id, creation_timestamp=1, exchange_order_id=exchange_id)
        self.recorder._did_create_order(MarketEvent.BuyOrderCreated.value, self.market, event)

    def _tracked(self, client_id="OID1", exchange_id="EX-1", lost=False):
        tracked = InFlightOrder(client_order_id=client_id, exchange_order_id=exchange_id,
                                trading_pair="XPL-USD", order_type=OrderType.LIMIT,
                                trade_type=TradeType.BUY, amount=Decimal("10"),
                                price=Decimal("0.1"), creation_timestamp=1)
        orders = self.market._order_tracker._lost_orders if lost else self.market._order_tracker.all_orders
        orders[client_id] = tracked

    def _fill(self, exchange_id="EX-1"):
        event = OrderFilledEvent(timestamp=2, order_id="OID1", trading_pair="XPL-USD",
                                 trade_type=TradeType.BUY, order_type=OrderType.LIMIT,
                                 price=Decimal("0.1"), amount=Decimal("1"),
                                 trade_fee=AddedToCostTradeFee(), exchange_trade_id="TRADE-1",
                                 exchange_order_id=exchange_id)
        self.recorder._did_fill_order(MarketEvent.OrderFilled.value, self.market, event)

    def _cancel(self, exchange_id="EX-1"):
        event = OrderCancelledEvent(timestamp=2, order_id="OID1", exchange_order_id=exchange_id)
        self.recorder._update_order_status(MarketEvent.OrderCancelled.value, self.market, event)

    def _store_id(self, client_id, exchange_id):
        """Puts this into the row of the order, as an older build has done."""
        with self.manager.get_new_session() as session:
            session.get(Order, client_id).exchange_order_id = exchange_id
            session.commit()

    def test_controller_trades_since_a_time_in_seconds(self):
        read = self.recorder.get_trades_of_controller
        self.assertEqual([], read("ladder", 2.125))
        for order_id, controller in (("OID1", "ladder"), ("OID2", "other"), ("OID3", None)):
            self._tracked(order_id)
            self.market._order_tracker.all_orders[order_id].controller_id = controller
            self._create(order_id)

        def fill(order_id, trade_id, timestamp):
            event = OrderFilledEvent(
                timestamp=timestamp, order_id=order_id, trading_pair="XPL-USD",
                trade_type=TradeType.BUY, order_type=OrderType.LIMIT, price=Decimal("0.1"),
                amount=Decimal("1"), trade_fee=AddedToCostTradeFee(), exchange_trade_id=trade_id)
            self.recorder._did_fill_order(MarketEvent.OrderFilled.value, self.market, event)

        fill("OID1", "later", 3)
        self.assertEqual(["later"], [row.exchange_trade_id for row in read("ladder", 2.125)])
        fill("OID2", "unrelated", 4)
        fill("OID3", "unassigned", 5)
        fill("OID1", "before", 2.124)
        fill("OID1", "at", 2.125)
        fill("OID1", "at", 2.125)
        trades = read("ladder", 2.125)
        self.assertEqual([("at", 2125), ("later", 3000)], [(t.exchange_trade_id, t.timestamp) for t in trades])
        self.assertTrue(all(isinstance(t, TradeFill) and t.controller_id == "ladder" for t in trades))
        self.assertEqual([], read("ladder", 3.001))
        with patch.object(self.manager, "get_new_session", side_effect=RuntimeError("unavailable")):
            with self.assertRaises(RuntimeError):
                read("ladder", 0)

    def test_controller_trades_between_clock_ticks_use_the_fill_time(self):
        self._tracked()
        order = self.market._order_tracker.all_orders["OID1"]
        order.controller_id = "ladder"
        self.market.current_timestamp = 100
        self.market.trigger_event = lambda tag, event: self.recorder._did_fill_order(tag.value, self.market, event)
        tracker = self.market._order_tracker = ClientOrderTracker(self.market)
        tracker.start_tracking_order(order)
        self._create()

        # All events have the same clock tick. The exchange reports one earlier trade late.
        since = 100.7009
        for trade_id, filled, received in (
                ("later", 100.8, 100810), ("before", 100.699, 100820),
                ("on-boundary", since, 100830), ("no-exchange-time", 0, 100850)):
            tracker.process_trade_update(TradeUpdate(
                trade_id=trade_id, client_order_id=order.client_order_id, exchange_order_id=order.exchange_order_id,
                trading_pair=order.trading_pair, fill_timestamp=filled, received_timestamp_ms=received,
                fill_price=order.price, fill_base_amount=Decimal(1), fill_quote_amount=order.price,
                fee=AddedToCostTradeFee()))

        read = self.recorder.get_trades_of_controller
        self.assertEqual([100000] * 4, [row.timestamp for row in read("ladder", 0)])
        self.assertEqual([("on-boundary", 100700), ("later", 100800), ("no-exchange-time", None)],
                         [(row.exchange_trade_id, row.exchange_timestamp_ms) for row in read("ladder", since)])
        self.assertEqual([], read("ladder", 100.851))

    def test_creation_resolves_id_from_exact_tracked_order(self):
        self._tracked()
        self._create()
        with self.manager.get_new_session() as session:
            self.assertEqual("EX-1", session.get(Order, "OID1").exchange_order_id)
            self.assertEqual("EX-1", session.query(OrderStatus).one().exchange_order_id)
        self.assertEqual("EX-1", self.recorder._lifecycle_writer.write.call_args.args[0].exchange_order_id)

    def test_later_fill_backfills_missing_id_without_duplicate_fill(self):
        self._create()
        self._fill()
        self._fill()
        with self.manager.get_new_session() as session:
            self.assertEqual("EX-1", session.get(Order, "OID1").exchange_order_id)
            self.assertEqual("EX-1", session.query(TradeFill).one().exchange_order_id)
            self.assertEqual(2, session.query(OrderStatus).count())
        self.market.add_exchange_order_ids_from_market_recorder.assert_any_call({"EX-1": "OID1"})

    def test_fill_uses_tracker_id_when_event_omits_it(self):
        self._create()
        self._tracked()
        self._fill(exchange_id=None)
        with self.manager.get_new_session() as session:
            self.assertEqual("EX-1", session.get(Order, "OID1").exchange_order_id)
            self.assertEqual("EX-1", session.query(TradeFill).one().exchange_order_id)

    def test_terminal_event_backfills_even_after_tracker_eviction(self):
        self._create()
        event = OrderCancelledEvent(timestamp=2, order_id="OID1", exchange_order_id="EX-1")
        self.recorder._update_order_status(MarketEvent.OrderCancelled.value, self.market, event)
        with self.manager.get_new_session() as session:
            self.assertEqual("EX-1", session.get(Order, "OID1").exchange_order_id)
            status = session.query(OrderStatus).filter_by(status="OrderCancelled").one()
            self.assertEqual("EX-1", status.exchange_order_id)
        self.assertEqual("EX-1", self.recorder._lifecycle_writer.write.call_args.args[0].exchange_order_id)

    def test_terminal_event_can_resolve_cached_or_lost_order_id(self):
        for lost in (False, True):
            with self.subTest(lost=lost):
                client_id = f"OID-{lost}"
                self._create(client_id)
                self._tracked(client_id, lost=lost)
                event = OrderCancelledEvent(timestamp=2, order_id=client_id)
                self.recorder._update_order_status(MarketEvent.OrderCancelled.value, self.market, event)
                with self.manager.get_new_session() as session:
                    self.assertEqual("EX-1", session.get(Order, client_id).exchange_order_id)

    def test_existing_order_id_is_not_overwritten_by_fill_or_terminal_event(self):
        self._create(exchange_id="EX-ORIGINAL")
        self._fill(exchange_id="EX-CONFLICT")
        event = OrderCancelledEvent(timestamp=3, order_id="OID1", exchange_order_id="EX-CONFLICT")
        self.recorder._update_order_status(MarketEvent.OrderCancelled.value, self.market, event)
        with self.manager.get_new_session() as session:
            self.assertEqual("EX-ORIGINAL", session.get(Order, "OID1").exchange_order_id)

    def test_unknown_id_stays_missing_and_other_orders_are_not_used(self):
        self._tracked(client_id="OTHER")
        self._create()
        event = OrderCancelledEvent(timestamp=2, order_id="OID1")
        self.recorder._update_order_status(MarketEvent.OrderCancelled.value, self.market, event)
        with self.manager.get_new_session() as session:
            self.assertIsNone(session.get(Order, "OID1").exchange_order_id)
            self.assertTrue(all(status.exchange_order_id is None for status in session.query(OrderStatus)))
        self.assertNotIn(None, {
            key for call in self.market.add_exchange_order_ids_from_market_recorder.call_args_list
            for key in call.args[0]})

    # HB-8.1: "UNKNOWN" is what NonKYC and other connectors give as the id when the answer to a creation did not say it.

    def test_the_placeholder_is_not_written_as_an_id(self):
        self._tracked(exchange_id="UNKNOWN")
        self._create(exchange_id="UNKNOWN")
        self._fill(exchange_id="UNKNOWN")
        self._cancel(exchange_id="UNKNOWN")
        with self.manager.get_new_session() as session:
            self.assertIsNone(session.get(Order, "OID1").exchange_order_id)
            self.assertEqual([None] * 3, [status.exchange_order_id for status in session.query(OrderStatus)])
            self.assertIsNone(session.query(TradeFill).one().exchange_order_id)
        self.assertEqual([None] * 3, [
            call.args[0].exchange_order_id for call in self.recorder._lifecycle_writer.write.call_args_list])
        self.market.add_exchange_order_ids_from_market_recorder.assert_called_once_with({})  # when the recorder started

    def test_the_real_id_replaces_the_placeholder(self):
        for report in (self._fill, self._cancel, lambda: self._create(exchange_id="EX-1")):
            for stored in (None, "UNKNOWN"):
                with self.subTest(report=report, stored=stored):
                    HummingbotBase.metadata.drop_all(self.engine)
                    HummingbotBase.metadata.create_all(self.engine)
                    self._create(exchange_id="UNKNOWN")
                    self._store_id("OID1", stored)
                    self.market.add_exchange_order_ids_from_market_recorder.reset_mock()

                    report()

                    with self.manager.get_new_session() as session:
                        self.assertEqual("EX-1", session.query(Order).one().exchange_order_id)
                    self.market.add_exchange_order_ids_from_market_recorder.assert_called_once_with({"EX-1": "OID1"})

    def test_a_fill_that_is_recorded_already_still_brings_the_real_id(self):
        for stored in (None, "UNKNOWN"):
            with self.subTest(stored=stored):
                HummingbotBase.metadata.drop_all(self.engine)
                HummingbotBase.metadata.create_all(self.engine)
                self._create(exchange_id="UNKNOWN")
                self._fill(exchange_id="UNKNOWN")
                self._store_id("OID1", stored)

                self._fill()

                with self.manager.get_new_session() as session:
                    self.assertEqual("EX-1", session.query(Order).one().exchange_order_id)
                    self.assertEqual(1, session.query(TradeFill).count())
                    self.assertEqual(2, session.query(OrderStatus).count())  # the creation and the first report

    def test_an_event_with_the_placeholder_takes_the_id_of_the_tracked_order(self):
        self._create(exchange_id="UNKNOWN")
        self._tracked()
        self._fill(exchange_id="UNKNOWN")
        with self.manager.get_new_session() as session:
            self.assertEqual("EX-1", session.get(Order, "OID1").exchange_order_id)
            self.assertEqual("EX-1", session.query(TradeFill).one().exchange_order_id)

    def test_no_order_is_found_by_the_placeholder_of_an_old_row(self):
        for client_id, exchange_id in (("OID1", "UNKNOWN"), ("OID2", "EX-2"), ("OID3", None)):
            self._create(client_id)
            self._store_id(client_id, exchange_id)
        self.market.add_exchange_order_ids_from_market_recorder.reset_mock()

        self._start_recorder()

        self.market.add_exchange_order_ids_from_market_recorder.assert_called_once_with({"EX-2": "OID2"})
        orders = self.recorder.get_orders_for_config_and_market(
            "identity-test.yml", self.market, with_exchange_order_id_present=True)
        self.assertEqual(["OID2"], [order.id for order in orders])

        # The event that ends such an order does not report it as an id either.
        self._cancel(exchange_id=None)
        self.assertIsNone(self.recorder._lifecycle_writer.write.call_args.args[0].exchange_order_id)
