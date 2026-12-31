"""How the connector for Webull places an order, looks it up and books its fills. It talks to the stand-in exchange."""

import asyncio
import json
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
from hummingbot.connector.exchange.webull import webull_constants as CONSTANTS
from hummingbot.connector.exchange.webull.webull_exchange import WebullExchange, _plain_text
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.utilities.polled_exchange import polled_constants
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    OrderNotSentError,
    PolledAnswerIncompleteError,
    PolledRefusalError,
)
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
# Of one order in an answer, by docs/webull/reference_order-detail.md.
REQUIRED_FIELDS = (
    "client_order_id", "entrust_type", "order_id", "order_type", "place_time_at", "side", "status", "symbol", "time_in_force",
    "total_quantity")


class WebullOrdersTestCase(WebullConnectorTestCase):
    """
    The stand-in shows all fields of an order, and the real recorder saves the orders in a database in memory. The settings
    know Webull with a fee of 1 percent, as the last phase will add it. No loop runs: a test says itself when to read.
    """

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
            self.connector._booked_reports.get(order_id), order_id in self.connector.in_flight_orders)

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
        required = set(REQUIRED_FIELDS)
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
    async def test_missing_cash_or_buying_power_keeps_usd_and_buy_holds_but_updates_positions(self):
        generation = self.connector.balance_generation("USD")
        self.assertIsNotNone(generation)
        self.patch(self.connector, "_time", return_value=generation + 1)
        existing = await self.place()
        held = self.connector.get_available_balance("USD")
        self.assertLess(held, Decimal(100_000))
        waiting, release = self.hold_back_the_placing()
        queued = self.start_order()
        await asyncio.wait_for(waiting.wait(), timeout=5)
        before = self.connector.get_available_balance("USD")
        for quantity, missing in enumerate(("buying_power", "cash_balance"), start=5):
            with self.subTest(missing=missing):
                self.stand_in.set_balance("BTC", quantity, quantity)
                usd = self.dialect.currency(2000, 100, 1900)
                del usd[missing]
                self.stand_in.change_next_answer(WebullDialect.BALANCES_PATH, account_currency_assets=[usd])
                with self.assertRaises(PolledAnswerIncompleteError):
                    await self.connector._update_balances()
                self.assertEqual(Decimal(quantity), self.connector.get_balance("BTC"))
                self.assertEqual(Decimal(100_000), self.connector.get_balance("USD"))
                self.assertEqual(generation, self.connector.balance_generation("USD"))
                self.assertEqual(generation, self.connector.balance_generation("BTC"))
                self.assertFalse(self.connector._are_balances_good)
                self.assertTrue(self.connector.is_balance_settling)
                self.assertIn(existing.client_order_id, self.connector._holds)
                release.set()
                self.assertIs(OrderState.FAILED, (await self.outcome_of(queued)).current_state)
                self.assertEqual([], self.sent_orders(queued))
                self.assertIn("USD", await self.refused_locally())
                self.assertEqual(before, self.connector.get_available_balance("USD"))
        self.assertIs(OrderState.OPEN, (await self.place(TradeType.SELL, "4")).current_state)
        self.stand_in.set_balance("USD", 2000, 1900)
        await self.connector._update_balances()
        self.assertEqual(generation + 1, self.connector.balance_generation("USD"))
        self.assertEqual(Decimal(1900), self.connector.get_available_balance("USD"))
        self.assertIs(OrderState.OPEN, (await self.place()).current_state)
        self.assertEqual(3, len(self.sent_orders()))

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
    async def test_only_a_priced_full_fill_can_supply_an_omitted_filled_quantity(self):
        order = await self.place()
        order_id = order.client_order_id
        self.stand_in.fill(order_id, "0.4", "100", fee="0.1")
        self.assertTrue(await self.read())
        self.stand_in.fill(order_id, "0.6", "99", fee="0.2")
        row = self.row_of(order)
        del row["filled_quantity"]
        before = self.what_is_known(order)
        wrong = [{"status": word} for word in ("PENDING", "SUBMITTED", "PARTIAL_FILLED", "FAILED", "CANCELLED")]
        wrong += [{"total_quantity": total} for total in ("0.8", "1.1", "none", None)]
        wrong += [{"filled_price": price} for price in (None, "0", "NaN")]
        wrong += [{"filled_quantity": amount} for amount in (None, "", "NaN")]
        for change in wrong:
            with self.subTest(change=change):
                self.stand_in.change_next_answer(ORDER, orders=[{**row, **change}])
                self.assertFalse(await self.read())
                self.assertEqual(before, self.what_is_known(order))
        self.stand_in.change_next_answer(ORDER, orders=[{k: v for k, v in row.items() if k != "filled_price"}])
        self.assertFalse(await self.read())
        self.assertEqual(before, self.what_is_known(order))
        self.stand_in.change_next_answer(ORDER, orders=[{**row, "total_quantity": "1.00"}])
        self.assertTrue(await self.read())
        self.assertIs(OrderState.FILLED, order.current_state)
        self.assertEqual([(Decimal("0.4"), Decimal(100)), (Decimal("0.6"), Decimal(99))], self.fills_of(order))
        self.assertEqual([CREATED, FILL, FILL, COMPLETED], self.names_of(order_id))
        self.assertEqual(1, len(self.sent_orders(order_id)))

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

    async def test_an_end_does_not_count_if_the_answer_does_not_fit_by_its_ids_its_symbol_and_its_side(self):
        """Nothing has filled. So the amounts of the fills cannot show that the answer is about something else."""
        order = await self.place()
        before = self.what_is_known(order)
        for state in (self.dialect.FAILED, self.dialect.CANCELED):
            row = self.row_of(order, status=state)
            changes = [{"client_order_id": "another"}, {"client_order_id": None}, {"orders": []}, {"orders": [row, row]}]
            changes += [{"orders": [{**row, name: value}]} for name, value in (
                ("client_order_id", "another"), ("client_order_id", None), ("client_order_id", ["another"]),
                ("order_id", "E-another"), ("order_id", None), ("symbol", "ETHUSD"), ("symbol", None), ("side", "SELL"),
                ("side", None))]
            for change in changes:
                with self.subTest(state=state, change=change):
                    self.stand_in.change_next_answer(ORDER, **{"orders": [row], **change})
                    with self.assertLogs(self.connector.logger(), level="ERROR"):
                        self.assertFalse(await self.read())
                    self.assertEqual(before, self.what_is_known(order))
        self.change_row(order, status=self.dialect.FAILED)
        self.assertTrue(await self.read())
        self.assertEqual((OrderState.FAILED, [CREATED, FAILURE]), (
            order.current_state, self.names_of(order.client_order_id)))

    async def test_an_end_does_not_count_if_the_answer_lacks_something_that_the_documentation_calls_required(self):
        """The ids, the symbol, the side and the state are right where they are there. Nothing has filled."""
        order = await self.place()
        before = self.what_is_known(order)
        for state in (self.dialect.FAILED, self.dialect.CANCELED):
            row = self.row_of(order, status=state)
            answers = {"no combo_type": {"orders": [row]}, "combo_type null": {"combo_type": None, "orders": [row]}}
            for name in REQUIRED_FIELDS:
                without = {other: value for other, value in row.items() if other != name}
                answers[f"no {name}"] = {"combo_type": "NORMAL", "orders": [without]}
                answers[f"{name} null"] = {"combo_type": "NORMAL", "orders": [{**row, name: None}]}
            for what, answer in answers.items():
                with self.subTest(state=state, what=what):
                    with (patch.object(self.dialect, "order_detail", lambda _: answer),
                          self.assertLogs(self.connector.logger(), level="ERROR")):
                        self.assertFalse(await self.read())
                    self.assertEqual(before, self.what_is_known(order))
        self.change_row(order, status=self.dialect.FAILED)
        self.assertTrue(await self.read())
        self.assertEqual(OrderState.FAILED, order.current_state)

    async def test_an_answer_that_fits_counts_whatever_else_it_says(self):
        """
        The price and the amount can be changed on Webull, and the other fields say nothing that this connector uses. The
        required ones have to be there, see the test before this one.
        """
        for changes in (
            {"limit_price": "99.5"}, {"limit_price": None}, {"total_quantity": "2"}, {"instrument_type": None},
            {"instrument_type": "EQUITY"}, {"order_type": "MARKET"}, {"time_in_force": "DAY"}, {"entrust_type": "AMOUNT"},
            {"combo_type": "MASTER"},
        ):
            with self.subTest(changes=changes):
                order = await self.place()
                self.stand_in.fill(order.client_order_id, "1", "99", fee="0.1")
                if "combo_type" in changes:
                    self.stand_in.change_next_answer(ORDER, **changes)  # it is next to the row
                else:
                    self.change_row(order, **changes)
                self.assertTrue(await self.read())
                self.assertEqual(
                    (OrderState.FILLED, [(Decimal(1), Decimal(99))]), (order.current_state, self.fills_of(order)))

    async def test_an_answer_counts_if_only_the_row_has_the_client_order_id(self):
        """Next to the row the documentation does not call it required."""
        order = await self.place()
        self.stand_in.fill(order.client_order_id, "1", "99", fee="0.1")
        answer = {"combo_type": "NORMAL", "orders": [self.row_of(order)]}
        with patch.object(self.dialect, "order_detail", lambda _: answer):
            self.assertTrue(await self.read())
        self.assertEqual((OrderState.FILLED, [(Decimal(1), Decimal(99))]), (order.current_state, self.fills_of(order)))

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

    async def test_a_reported_fee_is_the_increase_of_all_actual_amounts(self):
        order = await self.place(amount="4", price="120")
        for changes, fee in (
            ({"commission": self.commission("0.5"), "fees": []}, "0.5"),
            ({"commission": self.commission("0.6"), "fees": [self.fee("0.25"), self.fee("0.05")]}, "0.4"),
            ({"commission": self.commission("0"), "fees": [self.fee("1.5")]}, "0.6"),
            ({"commission": self.commission("2"), "fees": [self.fee("0")]}, "0.5"),
        ):
            with self.subTest(changes=changes):
                self.stand_in.fill(order.client_order_id, "1", "100")
                self.change_row(order, **changes)
                self.assertTrue(await self.read())
                self.assertEqual((Decimal(fee), REPORTED), self.fees_of(order)[-1])
        self.assertEqual((OrderState.FILLED, Decimal(2)), (order.current_state, order.cumulative_fee_paid("USD")))

    async def test_a_total_that_webull_says_is_taken_as_it_is_also_if_it_is_not_above_zero(self):
        for total, fee in (("0", "0"), ("0.00", "0"), ("-0.1", "-0.1"), ("1E-19", "0")):
            with self.subTest(total=total):
                order = await self.place()
                self.stand_in.fill(order.client_order_id, "1", "100")
                self.change_row(order, commission=self.commission(total), fees=[])
                self.assertTrue(await self.read())
                self.assertEqual((OrderState.FILLED, [(Decimal(fee), REPORTED)]), (order.current_state, self.fees_of(order)))

    async def test_a_large_total_is_taken_as_long_as_the_base_class_counts_with_it(self):
        """Up to 27 digits, and zeros at the end of the decimal places are none. The test after this one has totals with more."""
        for commission, fee, total in (
            ("1000000000", "0", "1000000000"), ("1000000000.000000000000000000", "0", "1000000000"),
            ("999999999.5", "0.5", "1000000000"), ("1234567890.12345678901234567", "0", "1234567890.12345678901234567"),
            ("9" * 27, "0", "9" * 27),
        ):
            with self.subTest(commission=commission, fee=fee):
                order = await self.place()
                self.stand_in.fill(order.client_order_id, "1", "100")
                self.change_row(order, commission=self.commission(commission), fees=[self.fee(fee)])
                self.assertTrue(await self.read())
                self.assertEqual((OrderState.FILLED, [(Decimal(total), REPORTED)]), (order.current_state, self.fees_of(order)))
        order = await self.place(amount="2")
        await self.book_fills(order, ("1000000000", "1000000000", REPORTED), ("1000000000.25", "0.25", REPORTED))

    async def test_a_fee_that_is_not_reported_is_estimated_and_logged_as_that(self):
        """
        1 percent of the 50 USD of the fill, never zero. So it is if the commission or the fees are missing, or one number in
        them. A part of the total would be too low. What is wrong with the fee does not touch the fill and the state.
        """
        for changes in (
            {"commission": None, "fees": None}, {"commission": None}, {"commission": None, "fees": [self.fee("0.1")]},
            {"fees": None}, {"commission": self.commission(None)}, {"commission": {"receivable_commission": "0.4"}},
            {"commission": self.commission("some")}, {"commission": self.commission(0.4)}, {"commission": "0.4"},
            {"commission": []}, {"fees": "0.4"}, {"fees": [self.fee(None)]}, {"fees": [self.fee("0.1"), None]},
            {"fees": [{"type": "MADE_UP", "receivable_value": "0.4"}]},
            # The base class uses no report that has a number with more than 27 digits. These have more.
            {"commission": self.commission("1E+50")}, {"commission": self.commission("1E+27")},
            {"commission": self.commission("1234567890.123456789012345678")},
            {"commission": self.commission("9E+26"), "fees": [self.fee("1E+26")]},
        ):
            with self.subTest(changes=changes):
                order = await self.place()
                self.stand_in.fill(order.client_order_id, "0.5", "100", fee="0.1")
                self.change_row(order, **changes)
                with self.assertLogs(self.connector.logger(), level="INFO") as logs:
                    self.assertTrue(await self.read())
                self.assertIn("It is booked with an estimate.", "\n".join(logs.output))
                self.assertEqual([(Decimal("0.5"), ESTIMATED)], self.fees_of(order))
                self.assertEqual(OrderState.PARTIALLY_FILLED, order.current_state)
                self.stand_in.end_order(order.client_order_id, self.dialect.CANCELED)
                self.assertTrue(await self.read())

    async def test_a_fee_is_estimated_as_a_whole_if_the_answer_does_not_have_one_of_its_two_parts_at_all(self):
        """The other part is good, but alone it would be too low. That there are no fees is said by an empty list."""
        for missing in ("commission", "fees"):
            with self.subTest(missing=missing):
                order = await self.place()
                self.stand_in.fill(order.client_order_id, "0.5", "100", fee="0.1")
                row = self.row_of(order, fees=[self.fee("0.2")])
                del row[missing]
                self.stand_in.change_next_answer(ORDER, orders=[row])
                self.assertTrue(await self.read())
                self.assertEqual(
                    (OrderState.PARTIALLY_FILLED, [(Decimal("0.5"), ESTIMATED)]), (order.current_state, self.fees_of(order)))
                # Otherwise the next pass asks for this one first, and it gets the changed answer about the next order.
                self.stand_in.end_order(order.client_order_id, self.dialect.CANCELED)
                self.assertTrue(await self.read())

    async def test_only_a_fill_with_an_estimate_is_logged_as_one(self):
        order = await self.place(amount="3", price="120")
        with self.assertLogs(self.connector.logger(), level="INFO") as logs:
            await self.book_fills(order, ("0.5", "0.5", REPORTED), (None, "1", ESTIMATED), ("2", "0.5", REPORTED))
        [line] = [line for line in logs.output if "estimate" in line]
        self.assertIn(f"the fee of fill {order.client_order_id}-2. It is booked with an estimate.", line)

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

    async def book_fills(self, order: InFlightOrder, *fills: tuple):
        """Each fill has a value of 100 USD. With it come the total that Webull says, and the fee and its source to expect."""
        for total, fee, source in fills:
            with self.subTest(total=total, fee=fee, source=source):
                self.stand_in.fill(order.client_order_id, "1", "100")
                self.change_row(order, commission=None if total is None else self.commission(total), fees=[])
                self.assertTrue(await self.read())
                self.assertEqual((Decimal(fee), source), self.fees_of(order)[-1])

    async def test_the_fee_of_a_fill_is_the_total_less_what_is_booked_whatever_the_total_was_before(self):
        """
        A total that Webull has not brought up to date yet gives a fee of zero, and one that is lower than the estimates gives
        some of them back. After each total the fees of the order are what Webull says.
        """
        order = await self.place(amount="7", price="120")
        await self.book_fills(
            order, ("0.5", "0.5", REPORTED), ("0.5", "0", REPORTED), ("0.4", "-0.1", REPORTED), (None, "1", ESTIMATED),
            (None, "1", ESTIMATED), ("0.5", "-1.9", REPORTED), ("3", "2.5", REPORTED))
        self.assertEqual((OrderState.FILLED, Decimal(3)), (order.current_state, order.cumulative_fee_paid("USD")))

    async def test_a_total_that_changes_without_a_fill_counts_with_the_next_fill(self):
        """Webull says the fee of the first fill only later. It is the same if there is a restart between the two."""
        for is_restarted in (False, True):
            with self.subTest(is_restarted=is_restarted):
                order = await self.place(amount="4", price="120")
                await self.book_fills(order, (None, "1", ESTIMATED))
                self.change_row(order, commission=self.commission("0.4"), fees=[])
                self.assertTrue(await self.read())
                self.assertEqual(1, len(order.order_fills))
                if is_restarted:
                    order = await self.after_a_restart(order)
                self.assertEqual([(Decimal(1), ESTIMATED)], self.fees_of(order))
                await self.book_fills(order, ("0.4", "-0.6", REPORTED), ("1.2", "0.8", REPORTED))
                self.assertEqual(Decimal("1.2"), order.cumulative_fee_paid("USD"))
                self.stand_in.end_order(order.client_order_id, self.dialect.CANCELED)
                self.assertTrue(await self.read())

    async def after_a_restart(self, order: InFlightOrder) -> InFlightOrder:
        await self.start_anew()
        return self.connector.in_flight_orders[order.client_order_id]

    async def test_the_total_corrects_an_estimate_also_right_after_a_restart(self):
        """The first answer after it has the next fill already."""
        order = await self.place(amount="3", price="120")
        await self.book_fills(order, ("0.5", "0.5", REPORTED), (None, "1", ESTIMATED))
        order = await self.after_a_restart(order)
        await self.book_fills(order, ("1.25", "-0.25", REPORTED))
        self.assertEqual((OrderState.FILLED, Decimal("1.25")), (order.current_state, order.cumulative_fee_paid("USD")))

    async def test_no_total_of_the_fees_is_saved_with_an_order(self):
        """Only what the base class saves: the hold, the booked report and the fingerprint."""
        order = await self.place(amount="3", price="120")
        await self.book_fills(order, ("0.5", "0.5", REPORTED))
        [saved] = self.connector.tracking_states.values()
        self.assertEqual({"polled_hold", "polled_report", "polled_fingerprint"}, set(saved) - set(order.to_json()))
        amount, value, fees = saved["polled_report"]
        self.assertEqual((Decimal(1), Decimal(100)), (Decimal(amount), Decimal(value)))
        self.assertEqual({"USD": Decimal("0.5")}, {token: Decimal(fee) for token, fee in fees.items()})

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
