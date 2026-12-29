"""How the connector for Webull places an order, looks it up and books its fills. It talks to the stand-in exchange."""

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from test.hummingbot.connector.exchange.webull.test_webull_rules_and_balances import (
    ACCOUNTS,
    BUDGETS,
    ORDER,
    WebullConnectorTestCase,
)
from test.hummingbot.connector.exchange.webull.webull_dialect import WebullDialect
from test.hummingbot.connector.utilities.polled_exchange import polled_stand_in
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from hummingbot.client.config.client_config_map import MarketDataCollectionConfigMap
from hummingbot.client.settings import AllConnectorSettings, ConnectorSetting, ConnectorType
from hummingbot.connector.exchange.webull import webull_constants as CONSTANTS
from hummingbot.connector.exchange.webull.webull_exchange import WebullExchange, _plain_text
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.utilities.polled_exchange import polled_constants
from hummingbot.connector.utilities.polled_exchange.polled_errors import OrderNotSentError, PolledRefusalError
from hummingbot.core.api_throttler import async_request_context_base, async_throttler
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
from hummingbot.core.data_type.trade_fee import TokenAmount
from hummingbot.core.event.event_forwarder import EventForwarder
from hummingbot.core.event.events import MarketEvent
from hummingbot.model import HummingbotBase

PLACE = WebullDialect.PLACE_PATH
CREATED, FILL, COMPLETED = "BuyOrderCreatedEvent", "OrderFilledEvent", "BuyOrderCompletedEvent"
CANCELLED, FAILURE = "OrderCancelledEvent", "MarketOrderFailureEvent"
REPORTED, ESTIMATED = "rest_poll", "rest_poll (fee estimated)"

UTILS_TEXT = """from decimal import Decimal

from hummingbot.core.data_type.trade_fee import TradeFeeSchema

DEFAULT_FEES = TradeFeeSchema(
    maker_percent_fee_decimal=Decimal("0.01"), taker_percent_fee_decimal=Decimal("0.01"))
"""


class Twice(str):
    """The name of a field that is in the answer already. A dictionary takes both, and both are written with the same name."""

    __hash__ = object.__hash__

    def __eq__(self, other: Any) -> bool:
        return self is other


class WebullOrdersTestCase(WebullConnectorTestCase):
    """
    The stand-in shows all fields of an order, and the real recorder saves the orders in a database in memory. The settings
    know Webull with a fee of 1 percent, as the last phase will add it. No loop runs: a test says itself when to read.
    """

    UTILS = "hummingbot.connector.exchange.webull.webull_utils"
    CONFIG_FILE = "webull.yml"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.dialect.shows_details = True
        self.stand_in.set_quote(self.PAIR, 100, 101)
        self.stand_in.set_balance("USD", 100_000, 100_000)
        self.patch(polled_constants, "PRICE_MAX_AGE", 300.0)  # nobody polls for the prices here
        self.patch(MarketsRecorder, "_shared_instance", None)  # another test can have left one
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)
        HummingbotBase.metadata.create_all(engine)
        self.sql = SimpleNamespace(get_new_session=lambda: Session(bind=engine))
        self.add_to_the_settings()
        await self.start_anew()

    def add_to_the_settings(self):
        """Until the end of the test. The base class reads DEFAULT_FEES from the file of the module."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = os.path.join(folder.name, "webull_utils.py")
        with open(path, "w") as file:
            file.write(UTILS_TEXT)
        spec = importlib.util.spec_from_file_location(self.UTILS, path)
        utils = sys.modules[self.UTILS] = importlib.util.module_from_spec(spec)
        self.addCleanup(sys.modules.pop, self.UTILS, None)
        spec.loader.exec_module(utils)
        settings, before = AllConnectorSettings.get_connector_settings(), {}
        if "webull" in settings:
            before["webull"] = settings["webull"]
        settings["webull"] = ConnectorSetting(
            name="webull", type=ConnectorType.Exchange, example_pair=self.PAIR, centralised=True, use_ethereum_wallet=False,
            trade_fee_schema=utils.DEFAULT_FEES, config_keys=None, is_sub_domain=False, parent_name=None,
            domain_parameter=None, use_eth_gas_lookup=False)

        def take_back():
            del settings["webull"]
            settings.update(before)

        self.addCleanup(take_back)

    async def start_anew(self):
        """As after a crash: a new connector gets the orders that were saved last, and reads everything else once."""
        self.connector = self.new_connector()
        recorder = MarketsRecorder(
            sql=self.sql, markets=[self.connector], config_file_path=self.CONFIG_FILE, strategy_name="webull",
            market_data_collection=MarketDataCollectionConfigMap(market_data_collection_enabled=False))
        recorder.start()
        recorder.restore_market_states(self.CONFIG_FILE, self.connector)
        self.events = self.listen_in_order()
        self.connector._set_current_timestamp(self.now)
        await self.read_everything()

    def listen_in_order(self) -> List[Any]:
        """
        Gets every event about an order from now on, one after the other as they come. The EventLogger of the other tests
        gives all fills after all other events, so it cannot show whether a fill came before the end of its order.
        """
        events: List[Any] = []
        self.listener = EventForwarder(events.append)  # it has to be held here: the connector only has a weak reference
        for tag in (
            MarketEvent.OrderFailure, MarketEvent.OrderCancelled, MarketEvent.OrderFilled, MarketEvent.BuyOrderCreated,
            MarketEvent.SellOrderCreated, MarketEvent.BuyOrderCompleted, MarketEvent.SellOrderCompleted,
        ):
            self.connector.add_listener(tag, self.listener)
        return events

    async def set_position(self, quantity: str):
        self.stand_in.set_balance("BTC", quantity, quantity)
        await self.connector._update_balances()

    def start_order(self, trade_type: TradeType = TradeType.BUY, amount: str = "1", price: str = "100",
                    trading_pair: Optional[str] = None) -> str:
        start = self.connector.buy if trade_type is TradeType.BUY else self.connector.sell
        return start(trading_pair or self.PAIR, Decimal(amount), OrderType.LIMIT, Decimal(price))

    async def outcome_of(self, order_id: str) -> InFlightOrder:
        """Waits until the connector has reported what became of the placing."""
        orders = self.connector._order_tracker
        await self.until(lambda: order_id in orders.all_orders and not orders.all_orders[order_id].is_pending_create)
        return orders.all_orders[order_id]

    async def place(self, *args, **kwargs) -> InFlightOrder:
        """See start_order."""
        return await self.outcome_of(self.start_order(*args, **kwargs))

    async def refused_locally(self, *args, **kwargs) -> str:
        """The order ends before any request for it leaves. Gives the text of its failure."""
        sent = self.number_of_requests(PLACE)
        order = await self.place(*args, **kwargs)
        self.assertEqual(OrderState.FAILED, order.current_state)
        self.assertEqual(sent, self.number_of_requests(PLACE))
        self.assertNotIn(order.client_order_id, self.connector.in_flight_orders)
        error_type, text = self.failure_of(order.client_order_id)
        self.assertEqual("OrderNotSentError", error_type)
        return text

    def hold_back_the_placing(self) -> tuple:
        """
        Each request that places an order waits for its budget until the second event. The first event says that one waits. It
        is like that until the end of the test.
        """
        execute_task, is_waiting, may_go_on = self.connector._throttler.execute_task, asyncio.Event(), asyncio.Event()

        @asynccontextmanager
        async def wait_for_capacity(limit_id):
            if limit_id == PLACE:
                is_waiting.set()
                await may_go_on.wait()
            async with execute_task(limit_id=limit_id):
                yield

        self.patch(self.connector._throttler, "execute_task", wait_for_capacity)
        return is_waiting, may_go_on

    def failure_of(self, order_id: str) -> tuple:
        """The type and the text of the one error with which this order has failed."""
        [failure] = [event for event in self.events if event.order_id == order_id and type(event).__name__ == FAILURE]
        return failure.error_type, failure.error_message

    async def read(self) -> bool:
        """One pass over the orders. False if one of them could not be read or used."""
        self.connector._has_read_failed = False
        await self.connector._update_order_status()
        return not self.connector._has_read_failed

    def sent_orders(self, order_id: Optional[str] = None) -> List[Dict[str, str]]:
        """Each order that has reached the stand-in in a request to place it, or only this one."""
        orders = [order for request in self.stand_in.requests_for(PLACE) for order in json.loads(request.body)["new_orders"]]
        return [order for order in orders if order_id in (None, order["client_order_id"])]

    def names_of(self, order_id: str) -> List[str]:
        """What was reported about this order, in the order in which it came."""
        return [type(event).__name__ for event in self.events if event.order_id == order_id]

    def what_is_known(self, order: InFlightOrder) -> tuple:
        """Everything that a read can change."""
        order_id = order.client_order_id
        return (
            order.to_json(), self.names_of(order_id), self.connector._holds.get(order_id),
            self.connector._booked_reports.get(order_id), self.connector._fee_totals.get(order_id),
            order_id in self.connector.in_flight_orders)

    def row_of(self, order: InFlightOrder, **changes) -> Dict[str, Any]:
        return self.dialect.order_detail(self.stand_in.orders[order.client_order_id], **changes)["orders"][0]

    def change_row(self, order: InFlightOrder, **changes):
        """The next answer about an order has this one, with these fields changed."""
        self.stand_in.change_next_answer(ORDER, orders=[self.row_of(order, **changes)])

    @staticmethod
    def fills_of(order: InFlightOrder) -> List[tuple]:
        return [(fill.fill_base_amount, fill.fill_price) for fill in order.order_fills.values()]

    @staticmethod
    def fees_of(order: InFlightOrder) -> List[tuple]:
        """The one amount of each fill in USD, and where it comes from."""
        fees = []
        for fill in order.order_fills.values():
            [charge] = fill.fee.flat_fees
            assert (charge.token, fill.fee.percent) == ("USD", 0), charge
            fees.append((charge.amount, fill.source_channel))
        return fees


class TestTheStandIn(WebullOrdersTestCase):
    """The other tests believe what it says about an order."""

    async def test_it_takes_only_an_order_that_is_written_as_documented_and_only_once(self):
        order = {
            "combo_type": "NORMAL", "client_order_id": "a" * 32, "symbol": "BTCUSD", "instrument_type": "CRYPTO", "market": "US",
            "order_type": "LIMIT", "limit_price": "80000", "quantity": "0.003", "side": "BUY", "time_in_force": "DAY",
            "entrust_type": "QTY"}

        async def send(new_order: Dict[str, Any], account_id: str = self.dialect.account_id) -> Any:
            return await self.connector._api_post(
                path_url=PLACE, is_auth_required=True, data={"account_id": account_id, "new_orders": [new_order]})

        async def assert_refused(code: str, *args):
            with self.assertRaises(PolledRefusalError) as caught:
                await send(*args)
            self.assertEqual(code, caught.exception.code)

        for name, value in (
            ("client_order_id", "a" * 33), ("client_order_id", ""), ("symbol", "BTC-USD"), ("symbol", "DOGEUSD"),
            ("order_type", "MARKET"), ("time_in_force", "IOC"), ("side", "buy"), ("entrust_type", "AMOUNT"), ("market", "HK"),
            ("limit_price", "8E+4"), ("limit_price", "0"), ("limit_price", 80000), ("quantity", "0.000000001"),
            ("quantity", "-1"), ("quantity", ".5"), ("more", "of it"),
        ):
            with self.subTest(name=name, value=value):
                await assert_refused("MADE_UP_NOT_AS_DOCUMENTED", {**order, name: value})
        for name in order:
            with self.subTest(missing=name):
                await assert_refused(
                    "MADE_UP_NOT_AS_DOCUMENTED", {other: value for other, value in order.items() if other != name})
        await assert_refused("ACCOUNT_ACCESS_DENIED", order, "FAKE-ACCOUNT-another-one")
        self.assertEqual({}, self.stand_in.orders)
        answer = await send(order)
        placed = self.stand_in.orders["a" * 32]
        self.assertEqual({"client_order_id": "a" * 32, "order_id": placed.exchange_order_id}, answer)
        self.assertEqual(
            ("BTC-USD", "BUY", Decimal(80000), Decimal("0.003")), (placed.pair, placed.side, placed.price, placed.amount))
        await assert_refused("MADE_UP_DUPLICATE_ID", order)

    async def test_it_answers_also_a_request_that_does_not_have_one_order_in_a_list(self):
        account_id = self.dialect.account_id
        bodies = [{"account_id": account_id, "new_orders": orders} for orders in (
            None, "one", 5, {}, {"0": {}}, [], [None], ["one"], [5], [[]], [{}], [{}, {}])]
        for body in (*bodies, {"account_id": account_id}, [], ["one"], "one", 5):
            with self.subTest(body=body):
                with self.assertRaises(PolledRefusalError) as caught:
                    await self.connector._api_post(path_url=PLACE, is_auth_required=True, data=body)
                self.assertEqual((417, "MADE_UP_NOT_AS_DOCUMENTED"), (caught.exception.status, caught.exception.code))
        self.assertEqual({}, self.stand_in.orders)

    async def test_its_answer_about_an_order_has_the_documented_fields(self):
        order = await self.place()
        params = {"account_id": self.dialect.account_id, "client_order_id": order.client_order_id}
        required = {
            "client_order_id", "entrust_type", "order_id", "order_type", "place_time_at", "side", "status", "symbol",
            "time_in_force", "total_quantity"}
        optional = {"instrument_type", "limit_price", "filled_quantity", "filled_price"}
        of_a_fill = {"filled_time_at", "commission", "fees"}
        for has_filled in (False, True):
            with self.subTest(has_filled=has_filled):
                if has_filled:
                    self.stand_in.fill(order.client_order_id, "0.4", "100", fee="0.1")
                answer = await self.connector._api_get(path_url=ORDER, params=params, is_auth_required=True)
                self.assertEqual({"client_order_id", "combo_order_id", "combo_type", "orders"}, set(answer))
                [row] = answer["orders"]
                self.assertEqual(required | optional | (of_a_fill if has_filled else set()), set(row))
        self.assertEqual(
            ("PARTIAL_FILLED", "0.4", "100", "0.1"),
            (row["status"], row["filled_quantity"], row["filled_price"], row["commission"]["actual_commission"]))
        self.assertRegex(row["filled_time_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")


class TestPlacing(WebullOrdersTestCase):
    async def test_the_request_is_the_one_of_the_documentation(self):
        """The example of docs/webull/trade-api_crypto.md with these numbers. Only GTC stands where the example has DAY."""
        for number, (trade_type, amount, price, trading_pair, texts) in enumerate((
            (TradeType.BUY, "0.0030", "80000", self.PAIR, ("BTCUSD", "80000", "0.003", "BUY")),
            (TradeType.SELL, "1.25", "100.10", self.PAIR, ("BTCUSD", "100.1", "1.25", "SELL")),
            (TradeType.BUY, "20", "5.5", self.OTHER_PAIR, ("ETHUSD", "5.5", "20", "BUY")),
        ), start=1):
            with self.subTest(texts=texts):
                order = await self.place(trade_type, amount, price, trading_pair)
                symbol, limit_price, quantity, side = texts
                expected = {"account_id": self.dialect.account_id, "new_orders": [{
                    "combo_type": "NORMAL", "client_order_id": order.client_order_id, "symbol": symbol,
                    "instrument_type": "CRYPTO", "market": "US", "order_type": "LIMIT", "limit_price": limit_price,
                    "quantity": quantity, "side": side, "time_in_force": "GTC", "entrust_type": "QTY"}]}
                requests = self.stand_in.requests_for(PLACE)
                self.assertEqual(number, len(requests))
                request = requests[-1]
                self.assertEqual(json.dumps(expected, separators=(",", ":")).encode(), request.body)
                self.assertEqual(("POST", PLACE), (request.method, request.target))
                self.assertTrue(self.dialect.is_signed(request))
                on_exchange = self.stand_in.orders[order.client_order_id]
                self.assertEqual(
                    (OrderState.OPEN, on_exchange.exchange_order_id), (order.current_state, order.exchange_order_id))
                self.assertEqual([f"{trade_type.name.title()}OrderCreatedEvent"], self.names_of(order.client_order_id))

    async def test_each_order_has_an_id_of_its_own_with_32_characters(self):
        order_ids = [(await self.place(amount="0.1")).client_order_id for _ in range(5)]
        self.assertEqual(5, len(set(order_ids)))
        for order_id in order_ids:
            self.assertRegex(order_id, r"^[0-9a-f]{32}$")
        self.assertEqual(order_ids, [order["client_order_id"] for order in self.sent_orders()])

    def test_a_number_is_a_plain_text_with_at_most_eight_decimals(self):
        for number, text in (
            ("1E+3", "1000"), ("120", "120"), ("100.10", "100.1"), ("5.000", "5"), ("0.5", "0.5"), ("1E-8", "0.00000001"),
            ("0.1234567800", "0.12345678"), ("123456789012.12345678", "123456789012.12345678"),
        ):
            with self.subTest(number=number):
                self.assertEqual(text, _plain_text(Decimal(number)))
        for number in ("0.123456789", "1E-9", "5.000000001"):
            with self.subTest(number=number), self.assertRaisesRegex(OrderNotSentError, "more than 8 decimal places"):
                _plain_text(Decimal(number))

    async def test_an_order_with_more_than_eight_decimals_is_not_sent(self):
        """Only a price can have them: the connector counts an amount in steps of eight decimals at the finest."""
        self.dialect.instruments = [self.dialect.instrument(
            "BTCUSD", price_step="0.000000001", lot_size="0.00000001", min_trade_qty="0.00000001")]
        await self.connector._update_trading_rules()
        self.assertIn(
            "more than 8 decimal places", await self.refused_locally(amount="20.00000001", price="0.123456789"))
        order = await self.place(amount="20.00000001", price="0.12345678")
        self.assertEqual(OrderState.OPEN, order.current_state)
        [sent] = self.sent_orders()
        self.assertEqual(("0.12345678", "20.00000001"), (sent["limit_price"], sent["quantity"]))

    async def test_an_order_above_the_maximum_value_is_refused_locally(self):
        """The rule of the instrument: 100,000 USD for one order."""
        self.stand_in.set_balance("USD", 200_000, 200_000)
        await self.connector._update_balances()
        self.assertIn("higher than the maximum value 100000", await self.refused_locally(amount="10", price="10000.01"))
        self.assertEqual(OrderState.OPEN, (await self.place(amount="10", price="10000")).current_state)

    async def test_no_other_type_of_order_is_sent(self):
        for order_type in (OrderType.MARKET, OrderType.LIMIT_MAKER):
            with self.subTest(order_type=order_type):
                order = await self.outcome_of(self.connector.buy(self.PAIR, Decimal(1), order_type, Decimal(100)))
                self.assertEqual(OrderState.FAILED, order.current_state)
                self.assertIn("not in the list of supported order types", self.failure_of(order.client_order_id)[1])
        self.assertEqual(0, self.number_of_requests(PLACE))

    async def test_nothing_is_sent_while_the_account_is_not_confirmed(self):
        """After a stop. The placing does not ask for the account by itself either."""
        await self.connector.stop_network()
        await self.update_quotes([self.PAIR])
        asked = self.number_of_requests(ACCOUNTS)
        self.assertIn("not confirmed since the last start", await self.refused_locally())
        self.assertEqual(asked, self.number_of_requests(ACCOUNTS))
        await self.read_everything()
        self.assertEqual(OrderState.OPEN, (await self.place()).current_state)

    async def test_an_order_that_waits_for_its_budget_does_not_leave_after_a_stop(self):
        """Also if the network runs again by then, with the same account, a good price and enough money."""
        for runs_again in (False, True):
            with self.subTest(runs_again=runs_again):
                await self.read_everything()
                is_waiting, may_go_on = self.hold_back_the_placing()
                order_id = self.start_order()
                await asyncio.wait_for(is_waiting.wait(), timeout=20)
                await self.connector.stop_network()
                if runs_again:
                    await self.read_everything()
                self.assertEqual(runs_again, self.connector._is_account_confirmed)
                may_go_on.set()
                self.assertEqual(OrderState.FAILED, (await self.outcome_of(order_id)).current_state)
                error_type, text = self.failure_of(order_id)
                self.assertEqual("OrderNotSentError", error_type)
                self.assertIn("has stopped before the order was sent", text)
                self.assertNotIn(order_id, self.connector.in_flight_orders)
        self.assertEqual(0, self.number_of_requests(PLACE))
        self.assertEqual(OrderState.OPEN, (await self.place()).current_state)

    async def test_no_order_is_sent_on_a_price_whose_quote_time_is_too_long_ago(self):
        """A buy neither. The quote itself is new enough, so only its quote_time tells. It is looked at right before the end too."""
        for trade_type in (TradeType.BUY, TradeType.SELL):
            with self.subTest(trade_type=trade_type):
                is_waiting, may_go_on = self.hold_back_the_placing()
                order_id = self.start_order(trade_type)
                await asyncio.wait_for(is_waiting.wait(), timeout=20)
                with patch.object(CONSTANTS, "WEBULL_QUOTE_MAX_AGE", -1.0):  # from now on it is too long ago
                    self.assertFalse(self.connector._last_good_quote(self.PAIR).is_old)
                    self.assertIn("The quote_time of the last price", await self.refused_locally(trade_type))
                    may_go_on.set()
                    self.assertEqual(OrderState.FAILED, (await self.outcome_of(order_id)).current_state)
                self.assertIn("The quote_time of the last price", self.failure_of(order_id)[1])
                self.assertEqual(0, len(self.sent_orders(order_id)))
                self.assertEqual(OrderState.OPEN, (await self.place(trade_type)).current_state)
        self.assertEqual(2, self.number_of_requests(PLACE))


class TestWhatASellLeaves(WebullOrdersTestCase):
    """At the best bid of 100 USD, 2.25 USD of a coin are 0.0225 of it. That much has to be left after every sell."""

    LACKS = "The available balance of BTC is lower"

    async def test_a_sell_that_leaves_less_than_the_reserve_is_refused_locally(self):
        await self.set_position("1")
        for amount, value_of_the_rest in (("0.9801", "1.99"), ("0.98", "2"), ("0.9776", "2.24"), ("0.9999", "0.01")):
            with self.subTest(value_of_the_rest=value_of_the_rest):
                self.assertEqual(Decimal(value_of_the_rest), (1 - Decimal(amount)) * 100)
                self.assertIn(self.LACKS, await self.refused_locally(TradeType.SELL, amount))
        self.assertEqual(0, self.number_of_requests(PLACE))
        self.assertEqual(OrderState.OPEN, (await self.place(TradeType.SELL, "0.9775")).current_state)  # it leaves 2.25 USD

    async def test_a_sell_of_the_whole_position_is_refused_locally(self):
        """Also of one that is worth less than what has to be left."""
        for quantity in ("1", "3", "0.0224", "0.0225"):
            with self.subTest(quantity=quantity):
                await self.set_position(quantity)
                self.assertIn(self.LACKS, await self.refused_locally(TradeType.SELL, quantity))
        self.assertEqual(({}, 0), (self.stand_in.orders, self.number_of_requests(PLACE)))

    async def test_two_sells_that_each_pass_alone_cannot_leave_less_together(self):
        await self.set_position("1")
        amounts = "0.5", "0.4776"
        for amount in amounts:
            order = await self.place(TradeType.SELL, amount)
            self.assertEqual(OrderState.OPEN, order.current_state)
            self.stand_in.end_order(order.client_order_id, self.dialect.CANCELED)
            self.assertTrue(await self.read())
            await self.connector._update_balances()
            self.assertEqual({}, self.connector._holds)
        # Now both at the same time: they would leave 2.24 USD.
        first, second = [self.start_order(TradeType.SELL, amount) for amount in amounts]
        self.assertEqual(
            [OrderState.OPEN, OrderState.FAILED], [(await self.outcome_of(each)).current_state for each in (first, second)])
        self.assertIn(self.LACKS, self.failure_of(second)[1])
        self.assertEqual((1, 0), (len(self.sent_orders(first)), len(self.sent_orders(second))))
        # And one after the other, with newer balances in between, in which Webull shows nothing of the open sell.
        await self.connector._update_balances()
        self.assertIn(self.LACKS, await self.refused_locally(TradeType.SELL, "0.4776"))
        self.assertEqual(OrderState.OPEN, (await self.place(TradeType.SELL, "0.4775")).current_state)
        self.assertIn(self.LACKS, await self.refused_locally(TradeType.SELL, "0.0224"))

    async def test_a_sell_is_refused_if_the_price_falls_while_it_waits_for_its_budget(self):
        """At a bid of 50 USD it would leave 1.125 USD."""
        await self.set_position("1")
        is_waiting, may_go_on = self.hold_back_the_placing()
        order_id = self.start_order(TradeType.SELL, "0.9775")
        await asyncio.wait_for(is_waiting.wait(), timeout=20)
        self.stand_in.set_quote(self.PAIR, 50, 51)
        await self.update_quotes([self.PAIR])
        may_go_on.set()
        self.assertEqual(OrderState.FAILED, (await self.outcome_of(order_id)).current_state)
        self.assertIn(self.LACKS, self.failure_of(order_id)[1])
        self.assertEqual(0, self.number_of_requests(PLACE))


class TestReading(WebullOrdersTestCase):
    async def test_the_request_has_the_account_and_the_client_order_id(self):
        order = await self.place()
        self.assertTrue(await self.read())
        [request] = self.stand_in.requests_for(ORDER)
        self.assertEqual("GET", request.method)
        self.assertEqual(
            {"account_id": self.dialect.account_id, "client_order_id": order.client_order_id}, request.parameters)

    async def test_an_order_that_was_accepted_and_failed_later_fails_only_with_the_read(self):
        order = await self.place()
        order_id = order.client_order_id
        self.stand_in.end_order(order_id, self.dialect.FAILED)
        self.assertEqual((OrderState.OPEN, [CREATED]), (order.current_state, self.names_of(order_id)))
        self.assertIn(order_id, self.connector.in_flight_orders)
        self.assertTrue(await self.read())
        self.assertEqual((OrderState.FAILED, [CREATED, FAILURE]), (order.current_state, self.names_of(order_id)))
        self.assertNotIn(order_id, self.connector.in_flight_orders)
        self.assertEqual(1, len(self.sent_orders()))

    async def test_what_each_word_of_webull_means(self):
        """With a fill SUBMITTED is partially filled, and FAILED is a cancel. An expired order is reported as CANCELLED."""
        for word, filled, state, names in (
            ("PENDING", None, OrderState.OPEN, []),
            ("SUBMITTED", None, OrderState.OPEN, []),
            ("SUBMITTED", "0.4", OrderState.PARTIALLY_FILLED, [FILL]),
            ("PARTIAL_FILLED", "0.4", OrderState.PARTIALLY_FILLED, [FILL]),
            ("FILLED", "1", OrderState.FILLED, [FILL, COMPLETED]),
            ("CANCELLED", None, OrderState.CANCELED, [CANCELLED]),
            ("CANCELLED", "0.4", OrderState.CANCELED, [FILL, CANCELLED]),
            ("FAILED", None, OrderState.FAILED, [FAILURE]),
            ("FAILED", "0.4", OrderState.CANCELED, [FILL, CANCELLED]),
        ):
            with self.subTest(word=word, filled=filled):
                order = await self.place()
                order_id = order.client_order_id
                if filled is not None:
                    self.stand_in.fill(order_id, filled, "100", fee="0.1")
                self.stand_in.orders[order_id].state = word
                self.assertTrue(await self.read())
                self.assertEqual((state, [CREATED, *names]), (order.current_state, self.names_of(order_id)))
                self.assertEqual([] if filled is None else [(Decimal(filled), Decimal(100))], self.fills_of(order))
                is_open = state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED)
                self.assertEqual(is_open, order_id in self.connector.in_flight_orders)

    async def test_any_other_word_changes_nothing_and_is_logged(self):
        order = await self.place()
        self.stand_in.fill(order.client_order_id, "0.4", "100", fee="0.1")
        before = self.what_is_known(order)
        for word in ("EXPIRED", "filled", "CANCELED", "", None, 5, ["FILLED"]):
            with self.subTest(word=word):
                self.change_row(order, status=word)
                with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
                    self.assertFalse(await self.read())
                self.assertIn("a word for the state of the order that is not in the list", "\n".join(logs.output))
                self.assertEqual(before, self.what_is_known(order))
        self.assertTrue(await self.read())
        self.assertEqual([CREATED, FILL], self.names_of(order.client_order_id))

    async def test_an_answer_that_does_not_fit_the_order_changes_nothing(self):
        order = await self.place()
        self.stand_in.fill(order.client_order_id, "0.4", "100", fee="0.1")
        before, row = self.what_is_known(order), self.row_of(order)
        changes = [{"orders": orders} for orders in ([], [row, row], None, "none", [None])]
        changes += [{"orders": [{**row, name: value}]} for name, value in (
            ("symbol", "ETHUSD"), ("symbol", "BTC"), ("symbol", None), ("side", "SELL"), ("side", None), ("side", ["BUY"]),
            ("client_order_id", "another"), ("order_id", "E-another"), ("filled_quantity", None), ("filled_quantity", "some"),
            ("filled_quantity", "NaN"), ("filled_quantity", True), ("filled_quantity", 0.4), ("filled_quantity", "-0.4"),
            ("filled_quantity", "1.1"), ("filled_price", None), ("filled_price", "some"), ("filled_price", "0"),
            ("filled_price", "-100"),
        )]
        for change in changes:
            with self.subTest(change=change):
                self.stand_in.change_next_answer(ORDER, **change)
                with self.assertLogs(self.connector.logger(), level="ERROR"):
                    self.assertFalse(await self.read())
                self.assertEqual(before, self.what_is_known(order))
        self.assertTrue(await self.read())
        self.assertEqual([(Decimal("0.4"), Decimal(100))], self.fills_of(order))

    async def test_an_end_does_not_count_if_the_answer_contradicts_the_order(self):
        """Nothing has filled. So the amounts of the fills cannot show that the answer is about something else."""
        order = await self.place()
        before = self.what_is_known(order)
        for state in (self.dialect.FAILED, self.dialect.CANCELED):
            row = self.row_of(order, status=state)
            changes = [{"client_order_id": "another"}, {"client_order_id": None}]
            changes += [{"combo_type": combo_type} for combo_type in ("MASTER", "normal", "", None, ["NORMAL"])]
            changes += [{"orders": [{**row, "total_quantity": quantity}]} for quantity in (
                "2", "0.5", "0", "-1", "some", "NaN", None, True, 1.0)]
            changes += [{"orders": [{**row, name: value}]} for name, value in (
                ("instrument_type", "EQUITY"), ("instrument_type", "crypto"), ("instrument_type", ""),
                ("instrument_type", ["CRYPTO"]), ("order_type", "MARKET"), ("order_type", "STOP_LOSS_LIMIT"),
                ("order_type", None), ("time_in_force", "DAY"), ("time_in_force", None), ("entrust_type", "AMOUNT"),
                ("entrust_type", None))]
            for change in changes:
                with self.subTest(state=state, change=change):
                    self.stand_in.change_next_answer(ORDER, **{"orders": [row], **change})
                    with self.assertLogs(self.connector.logger(), level="ERROR"):
                        self.assertFalse(await self.read())
                    self.assertEqual(before, self.what_is_known(order))
        self.change_row(order, status=self.dialect.FAILED, total_quantity="1.00")  # the same amount in other words
        self.assertTrue(await self.read())
        self.assertEqual((OrderState.FAILED, [CREATED, FAILURE]), (
            order.current_state, self.names_of(order.client_order_id)))

    async def test_an_answer_counts_without_the_type_of_the_instrument_and_with_another_limit_price(self):
        """The documentation does not call the first one required, and the second one can be changed on Webull."""
        for changes in ({"instrument_type": None}, {"limit_price": "99.5"}, {"limit_price": None}):
            with self.subTest(changes=changes):
                order = await self.place()
                self.stand_in.fill(order.client_order_id, "1", "99", fee="0.1")
                self.change_row(order, **changes)
                self.assertTrue(await self.read())
                self.assertEqual(
                    (OrderState.FILLED, [(Decimal(1), Decimal(99))]), (order.current_state, self.fills_of(order)))

    async def test_an_answer_with_a_field_that_comes_twice_changes_nothing(self):
        """The last one of the two would count, and the first of these would end the order."""
        order = await self.place()
        before, row = self.what_is_known(order), self.row_of(order)
        ended = {**row, Twice("status"): self.dialect.FAILED}
        self.assertEqual(("SUBMITTED", "FAILED"), (ended["status"], json.loads(json.dumps(ended))["status"]))
        for answer in (
            {"orders": [ended]}, {"orders": [{**row, Twice("status"): "SUBMITTED"}]},
            {"orders": [{**row, Twice("order_id"): row["order_id"]}]},
            {"orders": [{**row, "commission": {"actual_commission": "1", Twice("actual_commission"): "2"}}]},
        ):
            with self.subTest(answer=json.dumps(answer)):
                self.stand_in.change_next_answer(ORDER, **answer)
                with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
                    self.assertFalse(await self.read())
                self.assertIn("has a field twice", "\n".join(logs.output))
                self.assertEqual(before, self.what_is_known(order))
        self.assertTrue(await self.read())

    async def test_an_order_is_followed_to_its_end_while_the_network_runs(self):
        self.stand_in.set_quote(self.PAIR, 70, 71)  # what start_until_ready waits for
        await self.start_until_ready()
        order = await self.place(price="70")
        self.stand_in.fill(order.client_order_id, "0.4", "70", fee="0.1")
        await self.one_status_pass()
        await self.until(lambda: order.current_state is OrderState.PARTIALLY_FILLED)
        self.stand_in.fill(order.client_order_id, "0.6", "70", fee="0.1")
        await self.one_status_pass()
        await self.until(lambda: order.current_state is OrderState.FILLED)
        self.assertEqual([CREATED, FILL, FILL, COMPLETED], self.names_of(order.client_order_id))


class TestFills(WebullOrdersTestCase):
    async def test_the_price_of_a_fill_comes_from_the_difference_of_the_totals(self):
        """One at 100, then two at an average of 105: the second one is at 110."""
        order = await self.place(amount="3", price="120")
        order_id = order.client_order_id
        self.stand_in.fill(order_id, "1", "100", fee="1")
        self.assertTrue(await self.read())
        self.stand_in.fill(order_id, "1", "110", fee="1")
        row = self.row_of(order)
        self.assertEqual(("2", "105"), (row["filled_quantity"], row["filled_price"]))
        self.assertTrue(await self.read())
        self.assertEqual([(Decimal(1), Decimal(100)), (Decimal(1), Decimal(110))], self.fills_of(order))
        self.assertEqual([f"{order_id}-1", f"{order_id}-2"], list(order.order_fills))
        self.assertEqual(OrderState.PARTIALLY_FILLED, order.current_state)

    async def test_what_has_filled_between_two_reads_is_one_fill(self):
        order = await self.place(amount="2", price="120")
        for price in ("100", "110"):
            self.stand_in.fill(order.client_order_id, "1", price, fee="1")
        self.assertTrue(await self.read())
        self.assertEqual([(Decimal(2), Decimal(105))], self.fills_of(order))
        self.assertEqual([CREATED, FILL, COMPLETED], self.names_of(order.client_order_id))

    async def test_the_same_answer_books_nothing_again_also_after_a_restart(self):
        order_id = (await self.place(amount="2", price="120")).client_order_id
        self.stand_in.fill(order_id, "1", "100", fee="1")
        for _ in range(3):
            self.assertTrue(await self.read())
        self.assertEqual([CREATED, FILL], self.names_of(order_id))
        await self.start_anew()
        order = self.connector.in_flight_orders[order_id]
        for _ in range(2):
            self.assertTrue(await self.read())
        self.assertEqual(([], [(Decimal(1), Decimal(100))]), (self.names_of(order_id), self.fills_of(order)))
        self.stand_in.fill(order_id, "1", "110", fee="3")
        self.assertTrue(await self.read())
        self.assertEqual([(Decimal(1), Decimal(100)), (Decimal(1), Decimal(110))], self.fills_of(order))
        self.assertEqual([(Decimal(1), REPORTED), (Decimal(3), REPORTED)], self.fees_of(order))
        self.assertEqual((OrderState.FILLED, 1), (order.current_state, len(self.sent_orders())))

    async def test_an_average_price_with_many_digits_is_rounded_and_keeps_no_order_open(self):
        """The base class uses no number with more than 18 decimal places. The same text gives the same value each time."""
        order = await self.place(amount="0.6", price="40")
        self.stand_in.fill(order.client_order_id, "0.3", "33", fee="0.1")
        for _ in range(2):
            self.change_row(order, filled_price="33.33333333333333333333")
            self.assertTrue(await self.read())
        [fill] = order.order_fills.values()
        self.assertEqual((Decimal("0.3"), Decimal(10)), (fill.fill_base_amount, fill.fill_quote_amount))
        self.stand_in.fill(order.client_order_id, "0.3", "33", fee="0.1")
        self.change_row(order, filled_price="35.00000000000000000001")
        self.assertTrue(await self.read())
        self.assertEqual(OrderState.FILLED, order.current_state)
        self.assertEqual(Decimal(21), sum(fill.fill_quote_amount for fill in order.order_fills.values()))

    async def test_without_a_fill_the_price_can_be_missing_or_zero(self):
        order = await self.place()
        for price in (None, "0", "0.00"):
            with self.subTest(price=price):
                self.change_row(order, filled_price=price)
                self.assertTrue(await self.read())
                self.assertEqual((OrderState.OPEN, []), (order.current_state, self.fills_of(order)))

    async def test_the_time_of_a_fill_is_the_one_that_webull_says_or_our_own(self):
        moment = datetime(2025, 11, 11, 5, 44, 35, 385000, tzinfo=timezone.utc).timestamp()
        for text, said in (
            ("2025-11-11T05:44:35.385Z", moment), ("2025-11-11T05:44:35.385", None), ("soon", None), (None, None), (5, None),
        ):
            with self.subTest(text=text):
                order = await self.place(amount="0.1")
                self.stand_in.fill(order.client_order_id, "0.1", "100", fee="0.1")
                self.change_row(order, filled_time_at=text)
                asked_at = time.time()
                self.assertTrue(await self.read())
                [fill] = order.order_fills.values()
                if said is None:
                    self.assertTrue(asked_at <= fill.fill_timestamp <= time.time(), fill.fill_timestamp)
                else:
                    self.assertAlmostEqual(said, fill.fill_timestamp, places=3)


class TestFees(WebullOrdersTestCase):
    @staticmethod
    def commission(actual: Any) -> Dict[str, Any]:
        return {"actual_commission": actual, "receivable_commission": "9"}

    @staticmethod
    def fee(actual: Any) -> Dict[str, Any]:
        return {"type": "MADE_UP", "actual_value": actual, "receivable_value": "9"}

    async def test_a_reported_fee_is_the_increase_of_all_actual_amounts_and_is_logged_as_reported(self):
        order = await self.place(amount="4", price="120")
        for changes, fee in (
            ({"commission": self.commission("0.5"), "fees": []}, "0.5"),
            ({"commission": self.commission("0.6"), "fees": [self.fee("0.25"), self.fee("0.05")]}, "0.4"),
            ({"commission": None, "fees": [self.fee("1.5")]}, "0.6"),
            ({"commission": self.commission("2"), "fees": None}, "0.5"),
        ):
            with self.subTest(changes=changes):
                self.stand_in.fill(order.client_order_id, "1", "100")
                self.change_row(order, **changes)
                with self.assertLogs(self.connector.logger(), level="INFO") as logs:
                    self.assertTrue(await self.read())
                text = "\n".join(logs.output)
                self.assertIn("has the fee that Webull reports", text)
                self.assertNotIn("estimate", text)
                self.assertEqual((Decimal(fee), REPORTED), self.fees_of(order)[-1])
        self.assertEqual((OrderState.FILLED, Decimal(2)), (order.current_state, order.cumulative_fee_paid("USD")))

    async def test_a_fee_that_is_not_reported_is_estimated_and_logged_as_that(self):
        """1 percent of the 50 USD of the fill, never zero. What is wrong with the fee does not touch the fill and the state."""
        for changes in (
            {"commission": None, "fees": None}, {"commission": None, "fees": []}, {"commission": self.commission("0")},
            {"commission": self.commission("0.00"), "fees": [self.fee("0")]}, {"commission": self.commission(None)},
            {"commission": {"receivable_commission": "0.4"}}, {"commission": self.commission("some")},
            {"commission": self.commission(0.4)}, {"commission": self.commission("-0.1")}, {"commission": "0.4"},
            {"commission": []}, {"fees": "0.4"}, {"fees": [self.fee(None)]}, {"fees": [self.fee("0.1"), None]},
            {"commission": self.commission("1E-19")},  # nothing is left of it after the rounding
        ):
            with self.subTest(changes=changes):
                order = await self.place()
                self.stand_in.fill(order.client_order_id, "0.5", "100", fee="0.1")
                self.change_row(order, **changes)
                with self.assertLogs(self.connector.logger(), level="INFO") as logs:
                    self.assertTrue(await self.read())
                text = "\n".join(logs.output)
                self.assertIn("It is booked with an estimate.", text)
                self.assertNotIn("Webull reports", text)
                self.assertEqual([(Decimal("0.5"), ESTIMATED)], self.fees_of(order))
                self.assertEqual(OrderState.PARTIALLY_FILLED, order.current_state)
                self.stand_in.end_order(order.client_order_id, self.dialect.CANCELED)
                self.assertTrue(await self.read())

    async def test_a_fee_with_many_digits_is_rounded_and_keeps_no_order_open(self):
        """A small one that was counted as a float has 19 decimal places. The base class uses no report with more than 18."""
        order = await self.place(amount="0.2")
        for total, fee in (("0.0012345678901234567", "0.001234567890123457"), ("0.0022345678901234567", "0.001")):
            with self.subTest(total=total):
                self.stand_in.fill(order.client_order_id, "0.1", "100")
                for _ in range(2):  # the same text gives the same fee each time
                    self.change_row(order, commission=self.commission(total), fees=[])
                    self.assertTrue(await self.read())
                    if order.is_done:
                        break
                self.assertEqual((Decimal(fee), REPORTED), self.fees_of(order)[-1])
        self.assertEqual((OrderState.FILLED, 2), (order.current_state, len(order.order_fills)))

    async def test_a_total_that_has_not_risen_with_a_fill_is_no_fee_of_zero(self):
        """The fill gets the estimate of 1 USD. The next total has everything, and the fee of its fill is what is missing."""
        order = await self.place(amount="3", price="120")
        for total, fee, source in (("0.5", "0.5", REPORTED), ("0.5", "1", ESTIMATED), ("2.25", "0.75", REPORTED)):
            with self.subTest(total=total, fee=fee):
                self.stand_in.fill(order.client_order_id, "1", "100")
                self.change_row(order, commission=self.commission(total), fees=[])
                self.assertTrue(await self.read())
                self.assertEqual((Decimal(fee), source), self.fees_of(order)[-1])
        self.assertEqual(Decimal("2.25"), order.cumulative_fee_paid("USD"))

    async def book_fills(self, order: InFlightOrder, *fills: tuple):
        """Each fill has a value of 100 USD. With it come the total that Webull says, and the fee and its source to expect."""
        for total, fee, source in fills:
            with self.subTest(total=total, fee=fee, source=source):
                self.stand_in.fill(order.client_order_id, "1", "100")
                self.change_row(order, commission=None if total is None else self.commission(total), fees=[])
                self.assertTrue(await self.read())
                self.assertEqual((Decimal(fee), source), self.fees_of(order)[-1])

    async def test_a_total_that_stays_the_same_or_falls_takes_no_estimate_back(self):
        """Only one that is higher than each one before does. Then the fees of the order are what Webull says again."""
        order = await self.place(amount="7", price="120")
        await self.book_fills(
            order, ("0.5", "0.5", REPORTED), ("0.5", "1", ESTIMATED), ("0.5", "1", ESTIMATED), ("0.4", "1", ESTIMATED),
            (None, "1", ESTIMATED), ("0.5", "1", ESTIMATED), ("3", "-2.5", REPORTED))
        self.assertEqual((OrderState.FILLED, Decimal(3)), (order.current_state, order.cumulative_fee_paid("USD")))
        self.assertEqual({}, self.connector._fee_totals)

    async def test_a_total_that_has_risen_before_the_next_fill_is_not_the_fee_of_that_fill(self):
        """
        Webull says the fee of the first fill only later. The second fill comes with the same total. It is the same if there
        is a restart between the two: no fill has saved the total then.
        """
        for is_restarted in (False, True):
            with self.subTest(is_restarted=is_restarted):
                order = await self.place(amount="4", price="120")
                await self.book_fills(order, (None, "1", ESTIMATED))
                self.change_row(order, commission=self.commission("0.4"), fees=[])
                self.assertTrue(await self.read())
                self.assertEqual(1, len(order.order_fills))
                if is_restarted:
                    order = await self.after_a_restart(order)
                await self.book_fills(order, ("0.4", "1", ESTIMATED), ("1.2", "-0.8", REPORTED))
                self.assertEqual(Decimal("1.2"), order.cumulative_fee_paid("USD"))
                self.stand_in.end_order(order.client_order_id, self.dialect.CANCELED)
                self.assertTrue(await self.read())

    async def after_a_restart(self, order: InFlightOrder) -> InFlightOrder:
        await self.start_anew()
        return self.connector.in_flight_orders[order.client_order_id]

    async def test_the_total_corrects_an_estimate_also_right_after_a_restart(self):
        """The first answer after it has the next fill already. The total is lower than what is booked, but it has risen."""
        order = await self.place(amount="3", price="120")
        await self.book_fills(order, ("0.5", "0.5", REPORTED), (None, "1", ESTIMATED))
        order = await self.after_a_restart(order)
        await self.book_fills(order, ("1.25", "-0.25", REPORTED))
        self.assertEqual((OrderState.FILLED, Decimal("1.25")), (order.current_state, order.cumulative_fee_paid("USD")))
        self.assertEqual({}, self.connector._fee_totals)

    async def test_a_lower_total_after_a_restart_gives_nothing_back(self):
        """Also if the first answers after it say nothing of a fee and have no new fill. There was no estimate before."""
        for answers_without_a_fee in (0, 1, 2):
            with self.subTest(answers_without_a_fee=answers_without_a_fee):
                order = await self.place(amount="3", price="120")
                await self.book_fills(order, ("0.5", "0.5", REPORTED))
                order = await self.after_a_restart(order)
                for _ in range(answers_without_a_fee):
                    self.change_row(order, commission=None, fees=None)
                    self.assertTrue(await self.read())
                self.assertEqual(1, len(order.order_fills))
                await self.book_fills(order, ("0.4", "1", ESTIMATED))
                order = await self.after_a_restart(order)
                await self.book_fills(order, ("1.75", "0.25", REPORTED))
                self.assertEqual(
                    (OrderState.FILLED, Decimal("1.75")), (order.current_state, order.cumulative_fee_paid("USD")))

    async def test_the_same_total_takes_no_estimate_back_after_a_restart_either(self):
        order = await self.place(amount="5", price="120")
        await self.book_fills(order, ("0.5", "0.5", REPORTED), ("0.5", "1", ESTIMATED))
        await self.start_anew()
        order = self.connector.in_flight_orders[order.client_order_id]
        await self.book_fills(order, ("0.5", "1", ESTIMATED), ("1", "-1.5", REPORTED), ("1.25", "0.25", REPORTED))
        self.assertEqual((OrderState.FILLED, Decimal("1.25")), (order.current_state, order.cumulative_fee_paid("USD")))

    async def test_the_events_of_the_fills_have_the_fees(self):
        """They are what the recorder and the executors get."""
        order = await self.place(amount="2")
        self.stand_in.fill(order.client_order_id, "1", "100", fee="0.4")
        self.assertTrue(await self.read())
        self.stand_in.fill(order.client_order_id, "1", "100")
        self.assertTrue(await self.read())
        fills = [event for event in self.events if type(event).__name__ == FILL]
        self.assertEqual(
            [[TokenAmount("USD", Decimal("0.4"))], [TokenAmount("USD", Decimal(1))]],
            [event.trade_fee.flat_fees for event in fills])


class VirtualClock:
    """For the budgets: whoever waits for one moves the time on, and nothing else does."""

    def __init__(self):
        self.now = 1_000_000.0

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float):
        self.now += seconds
        await asyncio.sleep(0)


class TestTheBudget(WebullOrdersTestCase):
    async def test_twenty_open_orders_are_read_in_turn_and_within_the_budget(self):
        """
        With the real budgets and the real throttler. The stand-in and the throttler have the same clock here, so three minutes
        of reading take no time, and nothing depends on how fast this computer is.
        """
        clock, passes = VirtualClock(), 4
        self.patch(async_request_context_base, "time", clock)
        self.patch(async_throttler, "time", clock)
        self.patch(async_request_context_base, "asyncio", clock)
        self.patch(polled_stand_in, "time", SimpleNamespace(time=time.time, monotonic=clock.time))
        self.patch(CONSTANTS, "RATE_LIMITS", BUDGETS)
        await self.start_anew()
        order_ids = [self.start_order(amount="0.1") for _ in range(20)]
        for order_id in order_ids:
            self.assertEqual(OrderState.OPEN, (await self.outcome_of(order_id)).current_state)
        # Two at a time, as if somebody asked while a pass is under way.
        for _ in range(passes // 2):
            await asyncio.gather(self.connector._update_order_status(), self.connector._update_order_status())
        self.assertFalse(self.connector._has_read_failed)

        asked = [(moment, request.parameters["client_order_id"])
                 for moment, request in zip(self.stand_in.moments, self.stand_in.requests) if request.path == ORDER]
        self.assertEqual(20 * passes, len(asked))
        for start in range(0, len(asked), 20):
            self.assertEqual(set(order_ids), {order_id for _, order_id in asked[start:start + 20]})
        moments = [moment for moment, _ in asked]
        gaps = [later - earlier for earlier, later in zip(moments, moments[1:])]
        self.assertGreaterEqual(min(gaps), 2)
        self.assertLess(max(gaps), WebullExchange.ORDER_POLL_INTERVAL)  # the wait is a part of the time that a read may take
        self.assertGreater(moments[-1] - moments[0], 120)
        for start in moments:
            self.assertLessEqual(sum(start <= moment < start + 60 for moment in moments), 30)
