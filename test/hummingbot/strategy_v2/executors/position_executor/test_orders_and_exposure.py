"""A position executor closes what it opened exactly once, and never loses track of a fill.

The executor has a real order tracker and real events here, only the exchange is missing. The
tests ask two questions of every path: how many orders did it place to protect the position,
and does the record it leaves behind have every amount that filled, each once.
"""
import asyncio
from decimal import ROUND_DOWN, Decimal
from test.hummingbot.strategy_v2.executors.order_executor.test_terminal_exposure import (
    MANY_POLLS,
    ExecutorOnAConnectorTestCase,
)
from unittest.mock import AsyncMock, MagicMock, patch

from hummingbot.connector.exchange_py_base import ExchangePyBase
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.data_type.common import OrderType, PositionMode, PriceType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, TradeUpdate
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount
from hummingbot.core.event.event_forwarder import EventForwarder
from hummingbot.core.event.events import (
    BuyOrderCompletedEvent,
    MarketEvent,
    OrderCancelledEvent,
    SellOrderCompletedEvent,
)
from hummingbot.strategy_v2.executors.executor_orchestrator import PositionHold
from hummingbot.strategy_v2.executors.position_executor.data_types import (
    PositionExecutorConfig,
    TrailingStop,
    TripleBarrierConfig,
)
from hummingbot.strategy_v2.executors.position_executor.position_executor import PositionExecutor
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType

STEP = Decimal("0.0001")
MIN_ORDER_SIZE = Decimal("0.1")


def a_config(connector_name="binance", activation_bounds=None, **barriers) -> PositionExecutorConfig:
    """Buy 1 ETH at 100, with a stop loss at 95 and a take profit limit order at 110."""
    fields = dict(
        stop_loss=Decimal("0.05"),
        take_profit=Decimal("0.1"),
        time_limit=100_000,
        open_order_type=OrderType.LIMIT,
        take_profit_order_type=OrderType.LIMIT,
    )
    fields.update(barriers)
    return PositionExecutorConfig(
        id="test-position",
        timestamp=1000.0,
        connector_name=connector_name,
        trading_pair="ETH-USDT",
        side=TradeType.BUY,
        entry_price=Decimal("100"),
        amount=Decimal("1"),
        triple_barrier_config=TripleBarrierConfig(**fields),
        activation_bounds=activation_bounds,
    )


class PositionOnAConnectorTestCase(ExecutorOnAConnectorTestCase):
    def setUp(self):
        self.price = Decimal("100")
        super().setUp()
        self.strategy.sell.side_effect = self._sell
        no_sleep = patch.object(PositionExecutor, "_sleep", new_callable=AsyncMock)
        no_sleep.start()
        self.addCleanup(no_sleep.stop)
        structured_logger = patch(
            "hummingbot.strategy_v2.executors.position_executor.position_executor.get_structured_logger")
        self.emit = structured_logger.start().return_value.emit
        self.addCleanup(structured_logger.stop)

    def connect(self, connector_class, step=STEP):
        super().connect(connector_class, step)
        self.connector.trading_rules = {"ETH-USDT": TradingRule(
            "ETH-USDT", min_order_size=MIN_ORDER_SIZE, min_notional_size=Decimal("5"),
            min_base_amount_increment=step)}
        self.hold_balance("1000")
        self.sell_order_types = {}  # order ID -> the type the executor asked for
        self.sell_order_prices = {}
        self.connector.get_price_by_type.side_effect = lambda trading_pair, price_type: self.price
        self.connector.quantize_order_amount.side_effect = \
            lambda trading_pair, amount: amount.quantize(step, rounding=ROUND_DOWN)
        self.price = Decimal("100")
        self.strategy.current_timestamp = 1000.0
        self.strategy.cancel.reset_mock()

    def connect_perpetual(self) -> str:
        self.connect(ExchangePyBase)
        self.connector.position_mode = PositionMode.HEDGE
        self.strategy.connectors = {"binance_perpetual": self.connector}
        return "binance_perpetual"

    def hold_balance(self, base):
        self.connector.available_balances = {"ETH": Decimal(base), "USDT": Decimal("100000")}

    def _sell(self, connector_name, trading_pair, amount, order_type, price, position_action) -> str:
        order_id = f"OID-SELL-{len(self.placed) + 1}"
        self.placed[order_id] = amount
        self.sell_order_types[order_id] = order_type
        self.sell_order_prices[order_id] = price
        if self.on_placed is not None:
            self.on_placed(order_id)
        return order_id

    def track(self, order_id) -> InFlightOrder:
        order = InFlightOrder(
            client_order_id=order_id,
            trading_pair="ETH-USDT",
            order_type=self.sell_order_types.get(order_id, OrderType.LIMIT),
            trade_type=TradeType.SELL if "SELL" in order_id else TradeType.BUY,
            price=self.sell_order_prices.get(order_id, self.price),
            amount=self.placed[order_id],
            creation_timestamp=1000.0,
        )
        self.tracker.start_tracking_order(order)
        return order

    def fill(self, order_id, amount, trade="T", price=None):
        price = price or self.price
        amount = Decimal(amount)
        self.tracker.process_trade_update(TradeUpdate(
            trade_id=f"{trade}-{order_id}",
            client_order_id=order_id,
            exchange_order_id=f"E-{order_id}",
            trading_pair="ETH-USDT",
            fill_timestamp=1000.0,
            fill_price=price,
            fill_base_amount=amount,
            fill_quote_amount=amount * price,
            fee=AddedToCostTradeFee(flat_fees=[TokenAmount("USDT", Decimal("0.04"))]),
        ))

    async def open(self, order_id) -> InFlightOrder:
        order = self.track(order_id)
        await self.update(order_id, OrderState.OPEN)
        return order

    async def open_unannounced(self, order_id):
        """The connector has the order as open, and the executor has missed the event that says so."""
        self.track(order_id).current_state = OrderState.OPEN

    async def complete(self, order_id, amount=None):
        """The exchange fills the whole order, or what is left of it."""
        order = self.tracker.fetch_order(order_id) or await self.open(order_id)
        self.fill(order_id, amount or order.amount - order.executed_amount_base, trade="LAST")
        await self.update(order_id, OrderState.FILLED)

    def report_completed(self, order_id, base, quote):
        """A completion event with totals of its own, and not those of the order in the tracker."""
        event_tag, event_class = (
            (MarketEvent.SellOrderCompleted, SellOrderCompletedEvent) if "SELL" in order_id
            else (MarketEvent.BuyOrderCompleted, BuyOrderCompletedEvent))
        self.connector.trigger_event(event_tag, event_class(
            timestamp=1000.0, order_id=order_id, base_asset="ETH", quote_asset="USDT",
            base_asset_amount=Decimal(base), quote_asset_amount=Decimal(quote), order_type=OrderType.LIMIT))

    def report_cancelled(self, order_id):
        """A cancel event of an order the tracker does not have."""
        self.connector.trigger_event(
            MarketEvent.OrderCancelled, OrderCancelledEvent(timestamp=1000.0, order_id=order_id))

    def at_market_prices(self, read):
        """What it answers while the price falls, rises and is missing."""
        answers = []
        for price in ("90", "120", "NaN"):
            self.price = Decimal(price)
            answers.append(read())
        return answers

    async def reject(self, order_id):
        self.track(order_id)
        await self.update(order_id, OrderState.FAILED)

    async def drop(self, order_id):
        """The connector hears at last what became of an order it had lost, and lets go of it."""
        await self.update(order_id, OrderState.CANCELED)
        self.assertNotIn(order_id, self.tracker.lost_orders)

    def an_executor(self, **config) -> PositionExecutor:
        return PositionExecutor(self.strategy, a_config(**config), update_interval=0, max_retries=2)

    def a_running_executor(self, **config) -> PositionExecutor:
        executor = self.an_executor(**config)
        executor._status = RunnableStatus.RUNNING
        executor.register_events()
        return executor

    async def a_position(self, filled="1", entry_state=OrderState.FILLED, **config) -> PositionExecutor:
        """A running executor whose entry has filled this much and is in this state now."""
        executor = self.a_running_executor(**config)
        await self.poll(executor)
        self.assertEqual({"OID-BUY-1": Decimal("1")}, self.placed)
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", filled)
        if entry_state is not OrderState.OPEN:
            await self.update("OID-BUY-1", entry_state)
        return executor

    def expire(self, executor):
        self.strategy.current_timestamp = executor.end_time

    def reported_failures(self):
        return [call.kwargs["reason"] for call in self.emit.call_args_list
                if call.args[0] == "executor_terminal_failure"]

    def assert_placed(self, **amounts):
        """Exactly these orders were placed since the entry, in this order."""
        expected = {order_id.replace("_", "-"): Decimal(amount) for order_id, amount in amounts.items()}
        self.assertEqual({"OID-BUY-1": Decimal("1"), **expected}, self.placed)
        self.assertEqual(["OID-BUY-1", *expected], list(self.placed))

    def assert_ended(self, executor, close_type, held=()):
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)
        self.assertEqual(close_type, executor.close_type)
        self.assertEqual(
            [(order_id, Decimal(amount)) for order_id, amount in held],
            [(order_id, Decimal(amount)) for order_id, amount in self.held(executor)])

    def position_of(self, executor) -> PositionHold:
        position = PositionHold(executor.config.connector_name, "ETH-USDT", TradeType.BUY)
        position.add_orders_from_executor(executor.executor_info)
        return position


class TestBarriersActOnce(PositionOnAConnectorTestCase):
    async def test_two_barriers_that_trigger_together(self):
        """The time limit is reached in the same tick as another barrier. One market order closes the position."""
        trailing = TrailingStop(activation_price=Decimal("0.02"), trailing_delta=Decimal("0.01"))
        cases = {
            "stop loss": (CloseType.STOP_LOSS, ["90"], dict()),
            "take profit at the market": (
                CloseType.TAKE_PROFIT, ["120"], dict(take_profit_order_type=OrderType.MARKET)),
            "trailing stop": (
                CloseType.TRAILING_STOP, ["105", "101"], dict(take_profit=None, trailing_stop=trailing)),
            # Its order would rest in the book next to the one that closes the position.
            "take profit limit order": (CloseType.TIME_LIMIT, ["100"], dict()),
        }
        for name, (close_type, prices, config) in cases.items():
            with self.subTest(name):
                self.connect(ExchangePyBase)
                executor = await self.a_position(**config)
                for price in prices[:-1]:
                    self.price = Decimal(price)
                    await self.poll(executor)
                self.price = Decimal(prices[-1])
                self.expire(executor)

                await self.poll(executor, 3)

                self.assert_placed(OID_SELL_2="1")
                self.assertEqual({"OID-SELL-2": OrderType.MARKET}, self.sell_order_types)
                self.assertEqual(close_type, executor.close_type)
                await self.complete("OID-SELL-2")
                await self.poll(executor)
                self.assert_placed(OID_SELL_2="1")
                self.assert_ended(executor, close_type)

    async def test_an_amount_at_the_exchange_minimum(self):
        """The smallest amount the exchange takes is protected by the stop loss like any other."""
        executor = await self.a_position(filled="0.1", entry_state=OrderState.CANCELED)
        self.price = Decimal("90")

        await self.poll(executor, 3)

        self.assert_placed(OID_SELL_2="0.1")
        self.assertEqual({"OID-SELL-2": OrderType.MARKET}, self.sell_order_types)
        await self.complete("OID-SELL-2")
        await self.poll(executor)
        self.assert_ended(executor, CloseType.STOP_LOSS)

    async def test_an_amount_just_below_the_exchange_minimum(self):
        """No order can close it, so no barrier tries. The time limit still acts: it ends as a held position.

        That takes no price, so it must not wait for one either while the order book is empty.
        """
        for price in ("90", "NaN"):
            with self.subTest(price=price):
                self.connect(ExchangePyBase)
                executor = await self.a_position(filled="0.0999", entry_state=OrderState.CANCELED)
                self.price = Decimal(price)
                await self.poll(executor, 3)
                self.assertEqual(RunnableStatus.RUNNING, executor.status)

                self.expire(executor)
                await self.poll(executor)

                self.assert_placed()
                self.assert_ended(executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "0.0999")])
                self.assertIn("below exchange minimums", executor.get_custom_info()["terminal_failure_reason"])

    async def test_a_value_at_the_exchange_minimum(self):
        """0.5 at 10 is worth 5, the smallest value the exchange takes. The amount is far above its minimum."""
        executor = await self.a_position(filled="0.5", entry_state=OrderState.CANCELED)
        self.price = Decimal("10")

        await self.poll(executor, 3)

        self.assert_placed(OID_SELL_2="0.5")
        self.assertEqual({"OID-SELL-2": OrderType.MARKET}, self.sell_order_types)
        await self.complete("OID-SELL-2")
        await self.poll(executor)
        self.assert_ended(executor, CloseType.STOP_LOSS)

    async def test_a_value_just_below_the_exchange_minimum(self):
        """0.5 at 9.99 is worth less than 5. The stop loss does not try, and the time limit still acts."""
        executor = await self.a_position(filled="0.5", entry_state=OrderState.CANCELED)
        self.price = Decimal("9.99")
        await self.poll(executor, 3)
        self.assert_placed()
        self.assertEqual(RunnableStatus.RUNNING, executor.status)

        self.expire(executor)
        await self.poll(executor)

        self.assert_placed()
        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "0.5")])

    async def test_the_time_limit_below_the_minimum_with_the_entry_still_open(self):
        """The activation bounds of the entry need a price. While there is none they decide nothing."""
        for price in ("100", "NaN"):
            with self.subTest(price=price):
                self.connect(ExchangePyBase)
                executor = await self.a_position(
                    filled="0.05", entry_state=OrderState.OPEN, activation_bounds=[Decimal("0.5"), Decimal("0.5")])
                self.price = Decimal(price)
                await self.poll(executor, 3)
                self.assertEqual(RunnableStatus.RUNNING, executor.status)
                self.strategy.cancel.assert_not_called()

                self.expire(executor)
                await self.poll(executor)
                self.assertEqual(RunnableStatus.SHUTTING_DOWN, executor.status)
                self.strategy.cancel.assert_called_once()

                await self.update("OID-BUY-1", OrderState.CANCELED)

                self.assert_placed()
                self.assert_ended(executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "0.05")])

    async def test_no_entry_is_placed_while_there_is_no_price_for_its_activation_bounds(self):
        executor = self.a_running_executor(activation_bounds=[Decimal("0.5"), Decimal("0.5")])
        self.price = Decimal("NaN")
        await self.poll(executor, 3)
        self.assertEqual({}, self.placed)

        self.price = Decimal("100")
        await self.poll(executor)
        self.assert_placed()

    async def test_a_partly_filled_entry(self):
        """The rest of the entry is cancelled, and one order closes all it had filled by then.

        The price of a maker entry follows the best bid. Measured from that, there never was a loss.
        """
        for order_type in (OrderType.LIMIT, OrderType.LIMIT_MAKER):
            with self.subTest(order_type.name):
                self.connect(ExchangePyBase)
                executor = await self.a_position(
                    filled="0.4", entry_state=OrderState.OPEN, open_order_type=order_type, take_profit=None)
                self.price = Decimal("90")

                await self.poll(executor)
                self.assertEqual(CloseType.STOP_LOSS, executor.close_type)
                self.strategy.cancel.assert_called_once_with(
                    connector_name="binance", trading_pair="ETH-USDT", order_id="OID-BUY-1")
                self.assert_placed()

                self.fill("OID-BUY-1", "0.1", trade="LATE")
                await self.update("OID-BUY-1", OrderState.CANCELED)
                await self.poll(executor, 3)
                self.assert_placed(OID_SELL_2="0.5")
                await self.complete("OID-SELL-2")
                await self.poll(executor)
                self.assert_ended(executor, CloseType.STOP_LOSS)

    async def test_a_position_already_partly_closed(self):
        """The take profit order has sold a part. The stop loss sells the rest, and not the whole again."""
        executor = await self.a_position()
        await self.poll(executor)
        await self.open("OID-SELL-2")
        self.fill("OID-SELL-2", "0.3", price=Decimal("110"))
        self.price = Decimal("90")

        await self.poll(executor)
        self.strategy.cancel.assert_called_once()
        self.assert_placed(OID_SELL_2="1")

        await self.update("OID-SELL-2", OrderState.CANCELED)
        await self.poll(executor, 3)
        self.assert_placed(OID_SELL_2="1", OID_SELL_3="0.7")
        await self.complete("OID-SELL-3")
        await self.poll(executor)
        self.assert_ended(executor, CloseType.STOP_LOSS)
        self.assertEqual(Decimal("96"), executor.close_price)  # 0.3 at 110 and 0.7 at 90
        self.assertEqual(Decimal("196"), executor.filled_amount_quote)
        self.assertEqual(Decimal("-4.12"), executor.net_pnl_quote)  # with three fees of 0.04


class TestAClosingOrderForLessThanThePosition(PositionOnAConnectorTestCase):
    """The order fills completely, and yet it does not close the position."""

    async def test_the_rest_is_closed_by_another_order(self):
        """The balance covers only a part when the stop loss or the take profit order is placed."""
        cases = {
            "close order": (CloseType.STOP_LOSS, "90", dict(take_profit=None)),
            "take profit order": (CloseType.TAKE_PROFIT, "100", dict()),
        }
        for name, (close_type, price, config) in cases.items():
            with self.subTest(name):
                self.connect(ExchangePyBase)
                executor = await self.a_position(**config)
                self.price = Decimal(price)
                self.hold_balance("0.4")
                await self.poll(executor)
                await self.complete("OID-SELL-2")
                self.hold_balance("1000")

                await self.poll(executor, 3)

                self.assert_placed(OID_SELL_2="0.4", OID_SELL_3="0.6")
                self.assertEqual(OrderType.MARKET, self.sell_order_types["OID-SELL-3"])
                await self.complete("OID-SELL-3")
                await self.poll(executor)
                self.assert_ended(executor, close_type)

    async def test_the_rest_is_held_when_the_retries_are_used_up(self):
        executor = await self.a_position(take_profit=None)
        self.price = Decimal("90")
        self.hold_balance("0.4")
        await self.poll(executor)
        executor._current_retries = executor._max_retries

        await self.complete("OID-SELL-2")
        await self.poll(executor)

        self.assert_placed(OID_SELL_2="0.4")
        self.assert_ended(
            executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "1"), ("OID-SELL-2", "0.4")])
        self.assertEqual(["max_retries_exceeded_in_shutdown"], self.reported_failures())
        self.assertEqual(Decimal("0.6"), self.position_of(executor).net_amount_base)

    async def test_a_rest_below_the_exchange_minimum_does_not_change_how_it_ends(self):
        """A fee the exchange took from the balance without reporting it looks like this."""
        executor = await self.a_position(take_profit=None)
        self.price = Decimal("90")
        self.hold_balance("0.95")
        await self.poll(executor)
        await self.complete("OID-SELL-2")

        await self.poll(executor, 3)

        self.assert_placed(OID_SELL_2="0.95")
        self.assert_ended(executor, CloseType.STOP_LOSS)

    async def test_a_rest_below_the_exchange_minimum_is_held_when_the_retries_are_used_up(self):
        """No order can close it, but it is far more than the smallest quantity step, and it was bought."""
        executor = await self.a_position(take_profit=None)
        self.price = Decimal("90")
        self.hold_balance("0.95")
        await self.poll(executor)
        executor._current_retries = executor._max_retries

        await self.complete("OID-SELL-2")
        await self.poll(executor)

        self.assert_placed(OID_SELL_2="0.95")
        self.assert_ended(
            executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "1"), ("OID-SELL-2", "0.95")])
        self.assertEqual(["max_retries_exceeded_in_shutdown"], self.reported_failures())
        self.assertEqual(Decimal("0.05"), self.position_of(executor).net_amount_base)

    async def test_a_rest_that_is_worth_enough_once_the_order_has_filled(self):
        """The balance covers 0.6, and the other 0.4 are worth 4, less than an order needs. At 15 they are worth 6.

        Without a price nobody can tell, so the rest is not given up either.
        """
        for price, are_retries_used_up in (("15", False), ("15", True), ("NaN", True)):
            with self.subTest(price=price, are_retries_used_up=are_retries_used_up):
                self.connect(ExchangePyBase)
                executor = await self.a_position(take_profit=None)
                self.price = Decimal("10")
                self.hold_balance("0.6")
                await self.poll(executor)
                await self.complete("OID-SELL-2")
                self.hold_balance("1000")
                self.price = Decimal(price)
                if are_retries_used_up:
                    executor._current_retries = executor._max_retries

                await self.poll(executor)

                if are_retries_used_up:
                    self.assert_placed(OID_SELL_2="0.6")
                    self.assert_ended(
                        executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "1"), ("OID-SELL-2", "0.6")])
                else:
                    self.assert_placed(OID_SELL_2="0.6", OID_SELL_3="0.4")
                    await self.complete("OID-SELL-3")
                    await self.poll(executor)
                    self.assert_ended(executor, CloseType.STOP_LOSS)

    async def test_a_fill_of_the_entry_after_the_close_order_was_placed(self):
        """What can be closed is closed by another order, and what is too small for one is held."""
        for late in ("0.2", "0.05"):
            with self.subTest(late=late):
                self.connect(ExchangePyBase)
                executor = await self.a_position(filled="0.4", entry_state=OrderState.CANCELED, take_profit=None)
                self.price = Decimal("90")
                await self.poll(executor)
                self.assert_placed(OID_SELL_2="0.4")

                self.fill("OID-BUY-1", late, trade="LATE")
                await self.complete("OID-SELL-2")
                await self.poll(executor)

                if late == "0.2":
                    self.assert_placed(OID_SELL_2="0.4", OID_SELL_3="0.2")
                    await self.complete("OID-SELL-3")
                    await self.poll(executor)
                    self.assert_ended(executor, CloseType.STOP_LOSS)
                else:
                    self.assert_placed(OID_SELL_2="0.4")
                    self.assert_ended(
                        executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "0.45"), ("OID-SELL-2", "0.4")])

    async def test_what_a_filled_order_closed_without_its_fills_is_not_closed_again(self):
        """The exchange says that the order has filled. Its trades have not arrived, but it did sell 0.4.

        It asked for 90 and the order after it sells at 80, so together they closed the position at 84.
        """
        self.tracker.TRADE_FILLS_WAIT_TIMEOUT = 0.01
        executor = await self.a_position(take_profit=None)
        self.price = Decimal("90")
        self.hold_balance("0.4")
        await self.poll(executor)
        await self.open("OID-SELL-2")
        await self.update("OID-SELL-2", OrderState.FILLED)
        self.hold_balance("1000")
        self.price = Decimal("80")

        await self.poll(executor)

        self.assert_placed(OID_SELL_2="0.4", OID_SELL_3="0.6")
        executor._current_retries = executor._max_retries  # there is no rest that would have to be held
        await self.complete("OID-SELL-3")
        await self.poll(executor)
        self.assert_placed(OID_SELL_2="0.4", OID_SELL_3="0.6")
        self.assert_ended(executor, CloseType.STOP_LOSS)
        self.assertEqual(Decimal("84"), executor.close_price)


class TestRetriesExhausted(PositionOnAConnectorTestCase):
    """Two attempts are allowed. The base loop asks after every tick whether they are used up."""

    async def test_with_a_filled_entry(self):
        executor = await self.a_position()
        for order_id in ("OID-SELL-2", "OID-SELL-3"):
            await self.poll(executor)
            await self.reject(order_id)

        await self.poll(executor)

        self.assert_placed(OID_SELL_2="1", OID_SELL_3="1")
        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "1")])
        self.assertEqual(["max_retries_exceeded"], self.reported_failures())
        self.assertEqual(Decimal("1"), self.position_of(executor).net_amount_base)

    async def test_while_a_close_order_is_open(self):
        executor = await self.a_position(take_profit=None)
        self.price = Decimal("90")
        await self.poll(executor)
        await self.open("OID-SELL-2")
        executor._current_retries = executor._max_retries

        await self.poll(executor, MANY_POLLS)

        self.assertEqual(RunnableStatus.SHUTTING_DOWN, executor.status)
        self.assertEqual(CloseType.STOP_LOSS, executor.close_type)
        self.strategy.cancel.assert_not_called()
        await self.complete("OID-SELL-2")
        await self.poll(executor)
        self.assert_placed(OID_SELL_2="1")
        self.assert_ended(executor, CloseType.STOP_LOSS)
        self.assertEqual([], self.reported_failures())

    async def test_while_a_close_order_is_open_that_then_closes_only_a_part(self):
        executor = await self.a_position(take_profit=None)
        self.price = Decimal("90")
        await self.poll(executor)
        await self.open("OID-SELL-2")
        self.fill("OID-SELL-2", "0.4")
        executor._current_retries = executor._max_retries

        await self.update("OID-SELL-2", OrderState.CANCELED)
        await self.poll(executor)

        self.assert_placed(OID_SELL_2="1")
        self.assert_ended(
            executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "1"), ("OID-SELL-2", "0.4")])
        self.assertEqual(["max_retries_exceeded_in_shutdown"], self.reported_failures())
        self.assertEqual(Decimal("0.6"), self.position_of(executor).net_amount_base)

    async def test_while_the_close_waits_for_a_cancel(self):
        executor = await self.a_position()
        await self.poll(executor)
        await self.open("OID-SELL-2")
        self.price = Decimal("90")
        await self.poll(executor)
        self.assertTrue(executor._pending_close_after_cancel)
        executor._current_retries = executor._max_retries

        await self.poll(executor)
        self.assertEqual(RunnableStatus.SHUTTING_DOWN, executor.status)

        await self.update("OID-SELL-2", OrderState.CANCELED)
        self.assert_placed(OID_SELL_2="1", OID_SELL_3="1")
        await self.complete("OID-SELL-3")
        await self.poll(executor)
        self.assert_ended(executor, CloseType.STOP_LOSS)

    async def test_with_the_entry_still_open(self):
        """The order is not abandoned: it is cancelled, and the executor waits to learn what it filled."""
        executor = await self.a_position(filled="0.4", entry_state=OrderState.OPEN, take_profit=None)
        executor._current_retries = executor._max_retries

        await self.poll(executor, MANY_POLLS)
        self.assertEqual(RunnableStatus.SHUTTING_DOWN, executor.status)
        self.strategy.cancel.assert_called_with(
            connector_name="binance", trading_pair="ETH-USDT", order_id="OID-BUY-1")

        self.fill("OID-BUY-1", "0.1", trade="LATE")
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        self.assert_placed()
        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "0.5")])
        self.assertEqual(["max_retries_exceeded"], self.reported_failures())

    def reject_later(self, order_id):
        """The exchange refuses the order after the tick that placed it, as it does live."""
        self.answers.append(asyncio.ensure_future(self.reject(order_id)))

    async def test_no_order_follows_the_last_failure_in_the_control_loop(self):
        self.on_placed = self.reject_later
        executor = self.an_executor()

        await self.run_control_loop(executor)

        self.assertEqual(["OID-BUY-1", "OID-BUY-2"], list(self.placed))
        self.assert_ended(executor, CloseType.FAILED)
        self.assertEqual(["max_retries_exceeded"], self.reported_failures())

    async def test_the_entry_is_held_after_the_last_failure_in_the_control_loop(self):
        def answer(order_id):
            if "BUY" in order_id:
                self.answers.append(asyncio.ensure_future(self.complete(order_id)))
            else:
                self.reject_later(order_id)

        self.on_placed = answer
        executor = self.an_executor()

        await self.run_control_loop(executor)

        self.assert_placed(OID_SELL_2="1", OID_SELL_3="1")
        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "1")])


class TestLostOrders(PositionOnAConnectorTestCase):
    """The connector reports a failure when it only cannot find an order. The order can still fill."""

    async def test_a_lost_entry_is_kept_and_can_still_fill(self):
        executor = self.a_running_executor()
        await self.poll(executor)
        await self.open("OID-BUY-1")
        await self.lose("OID-BUY-1")

        with patch.object(executor.logger(), "warning") as warning:
            await self.poll(executor, MANY_POLLS)
        self.assert_placed()
        self.assertEqual(0, executor._current_retries)
        self.assertIn("OID-BUY-1", warning.call_args.args[0])
        self.assertLess(warning.call_count, MANY_POLLS)

        self.fill("OID-BUY-1", "1")
        await self.poll(executor)
        self.assert_placed(OID_SELL_2="1")

    async def test_a_lost_entry_without_a_fill_is_replaced_once_it_is_dropped(self):
        executor = self.a_running_executor()
        await self.poll(executor)
        await self.open("OID-BUY-1")
        await self.lose("OID-BUY-1")
        await self.drop("OID-BUY-1")

        await self.poll(executor, 3)

        self.assert_placed(OID_BUY_2="1")
        self.assertEqual(1, executor._current_retries)

    async def test_a_lost_entry_is_not_replaced_once_the_time_limit_is_reached(self):
        executor = self.a_running_executor()
        await self.poll(executor)
        await self.open("OID-BUY-1")
        await self.lose("OID-BUY-1")
        await self.drop("OID-BUY-1")
        self.expire(executor)

        await self.poll(executor, 2)

        self.assert_placed()
        self.assert_ended(executor, CloseType.TIME_LIMIT)

    async def test_a_lost_entry_with_a_fill_is_the_position_once_it_is_dropped(self):
        executor = await self.a_position(filled="0.4", entry_state=OrderState.OPEN, take_profit=None)
        await self.lose("OID-BUY-1")
        await self.drop("OID-BUY-1")
        await self.poll(executor, 3)
        self.assert_placed()

        self.price = Decimal("90")
        await self.poll(executor, 3)
        self.assert_placed(OID_SELL_2="0.4")
        await self.complete("OID-SELL-2")
        await self.poll(executor)
        self.assert_ended(executor, CloseType.STOP_LOSS)

    async def test_no_close_order_is_placed_while_the_take_profit_order_is_lost(self):
        for connect in (lambda: "binance", self.connect_perpetual):
            self.connect(ExchangePyBase)
            connector_name = connect()
            with self.subTest(connector_name):
                executor = await self.a_position(connector_name=connector_name)
                await self.poll(executor)
                await self.open("OID-SELL-2")
                await self.lose("OID-SELL-2")
                self.price = Decimal("90")

                await self.poll(executor, MANY_POLLS)
                self.assertEqual(CloseType.STOP_LOSS, executor.close_type)
                self.assertEqual(RunnableStatus.SHUTTING_DOWN, executor.status)
                self.assert_placed(OID_SELL_2="1")

                self.fill("OID-SELL-2", "0.3")
                await self.drop("OID-SELL-2")
                await self.poll(executor, 3)
                self.assert_placed(OID_SELL_2="1", OID_SELL_3="0.7")
                await self.complete("OID-SELL-3")
                await self.poll(executor)
                self.assert_ended(executor, CloseType.STOP_LOSS)

    async def test_no_close_order_is_placed_while_the_take_profit_order_is_not_confirmed(self):
        """It cannot be cancelled yet, and it may be live. Once it is confirmed the cancel is asked for first.

        The connector has it in its tracker from the start, before the exchange has answered. However long it is
        until the next poll, the time for the cancel starts only when the cancel is asked for.
        """
        for connect in (lambda: "binance", self.connect_perpetual):
            for is_tracked in (False, True):
                self.connect(ExchangePyBase)
                connector_name = connect()
                with self.subTest(connector_name, is_tracked=is_tracked):
                    executor = await self.a_position(connector_name=connector_name)
                    await self.poll(executor)
                    if is_tracked:
                        self.track("OID-SELL-2")
                    self.price = Decimal("90")

                    await self.poll(executor, MANY_POLLS)
                    self.assertEqual(CloseType.STOP_LOSS, executor.close_type)
                    self.assert_placed(OID_SELL_2="1")
                    self.strategy.cancel.assert_not_called()

                    if not is_tracked:
                        self.track("OID-SELL-2")
                    await self.update("OID-SELL-2", OrderState.OPEN)
                    self.strategy.current_timestamp += 60
                    await self.poll(executor)
                    self.strategy.cancel.assert_called_once_with(
                        connector_name=connector_name, trading_pair="ETH-USDT", order_id="OID-SELL-2")
                    self.assert_placed(OID_SELL_2="1")

                    await self.update("OID-SELL-2", OrderState.CANCELED)
                    self.assert_placed(OID_SELL_2="1", OID_SELL_3="1")
                    await self.complete("OID-SELL-3")
                    await self.poll(executor)
                    self.assert_ended(executor, CloseType.STOP_LOSS)

    async def test_no_close_order_is_placed_while_a_partly_filled_take_profit_order_is_not_confirmed(self):
        """The trade is reported before the answer to the request, so the executor has the order already."""
        for connect in (lambda: "binance", self.connect_perpetual):
            self.connect(ExchangePyBase)
            connector_name = connect()
            with self.subTest(connector_name):
                executor = await self.a_position(connector_name=connector_name)
                await self.poll(executor)
                self.track("OID-SELL-2")
                self.fill("OID-SELL-2", "0.3")
                self.price = Decimal("90")

                await self.poll(executor, MANY_POLLS)
                self.assertEqual(CloseType.STOP_LOSS, executor.close_type)
                self.assert_placed(OID_SELL_2="1")

                await self.update("OID-SELL-2", OrderState.CANCELED)
                self.assert_placed(OID_SELL_2="1", OID_SELL_3="0.7")

    async def test_a_lost_take_profit_order_that_fills_closes_the_position(self):
        executor = await self.a_position()
        await self.poll(executor)
        await self.open("OID-SELL-2")
        await self.lose("OID-SELL-2")
        await self.poll(executor, 3)

        self.fill("OID-SELL-2", "1", price=Decimal("110"))
        await self.poll(executor)

        self.assert_placed(OID_SELL_2="1")
        self.assert_ended(executor, CloseType.TAKE_PROFIT)
        self.assertEqual(Decimal("110"), executor.close_price)

    async def test_a_lost_close_order_is_replaced_only_for_what_it_left(self):
        executor = await self.a_position(take_profit=None)
        self.price = Decimal("90")
        await self.poll(executor)
        await self.open("OID-SELL-2")
        await self.lose("OID-SELL-2")
        await self.poll(executor, MANY_POLLS)
        self.assert_placed(OID_SELL_2="1")

        self.fill("OID-SELL-2", "0.4")
        await self.drop("OID-SELL-2")
        await self.poll(executor, 3)

        self.assert_placed(OID_SELL_2="1", OID_SELL_3="0.6")
        await self.complete("OID-SELL-3")
        await self.poll(executor)
        self.assert_ended(executor, CloseType.STOP_LOSS)

    async def test_a_completion_does_not_release_a_lost_order_that_can_still_fill(self):
        """The event tells of 0.4 where the executor knew of 0.3. The order was for 1, and it is still lost."""
        executor = await self.a_position()
        await self.poll(executor)
        await self.open("OID-SELL-2")
        self.fill("OID-SELL-2", "0.3")
        await self.lose("OID-SELL-2")
        self.report_completed("OID-SELL-2", base="0.4", quote="40")

        await self.poll(executor, MANY_POLLS)
        self.assertEqual(RunnableStatus.RUNNING, executor.status)
        self.assert_placed(OID_SELL_2="1")

        self.fill("OID-SELL-2", "0.1", trade="LATE")  # the event had counted this trade already
        self.assertEqual(Decimal("0.6"), executor.amount_to_close)
        await self.drop("OID-SELL-2")
        await self.poll(executor, 3)
        self.assert_placed(OID_SELL_2="1", OID_SELL_3="0.6")
        await self.complete("OID-SELL-3")
        await self.poll(executor)
        self.assert_ended(executor, CloseType.TAKE_PROFIT)

    async def test_a_lost_order_the_executor_never_had_is_kept_until_it_is_dropped(self):
        """It has missed the creation and the loss, and knows only the ID and that the order was for 1.

        In the second case an event tells of 0.4, more than the connector has. The rest can still fill all the same.
        """
        for completed, left in ((None, "0.7"), ("0.4", "0.6")):
            with self.subTest(completed=completed):
                self.connect(ExchangePyBase)
                executor = await self.a_position()
                await self.poll(executor)
                executor.unregister_events()
                await self.open("OID-SELL-2")
                self.fill("OID-SELL-2", "0.3")
                await self.lose("OID-SELL-2")
                executor.register_events()
                if completed is not None:
                    self.report_completed("OID-SELL-2", base=completed, quote="40")

                await self.poll(executor, MANY_POLLS)
                self.assertEqual(RunnableStatus.RUNNING, executor.status)
                self.assert_placed(OID_SELL_2="1")
                self.assertEqual(Decimal(left), executor.amount_to_close)

                await self.drop("OID-SELL-2")
                await self.poll(executor, 3)
                self.assert_placed(OID_SELL_2="1", OID_SELL_3=left)
                self.assertEqual(1, executor._current_retries)
                await self.complete("OID-SELL-3")
                await self.poll(executor)
                self.assert_ended(executor, CloseType.TAKE_PROFIT)

    async def test_a_filled_answer_does_not_complete_a_lost_order(self):
        """The tracker takes the answer "filled" after it has lost the order, without the missing fills.

        Only what has filled counts, as in the order executor. The rest of the position is closed by one more
        order, and not given up without a record.
        """
        async def answer_first(answer):
            await answer
            await self.poll(executor, MANY_POLLS)
            self.assert_placed(OID_SELL_2="1")
            await self.drop("OID-SELL-2")

        async def drop_first(answer):
            await self.drop("OID-SELL-2")
            await answer

        cases = {
            "take profit order": (CloseType.TAKE_PROFIT, "100", dict()),
            "close order": (CloseType.STOP_LOSS, "90", dict(take_profit=None)),
        }
        for name, (close_type, price, config) in cases.items():
            for end in (answer_first, drop_first):
                with self.subTest(name, end=end.__name__):
                    self.connect(ExchangePyBase)
                    self.tracker.TRADE_FILLS_WAIT_TIMEOUT = 0.01
                    executor = await self.a_position(**config)
                    self.price = Decimal(price)
                    await self.poll(executor)
                    order = await self.open("OID-SELL-2")
                    self.fill("OID-SELL-2", "0.3")
                    answer = asyncio.ensure_future(self.update("OID-SELL-2", OrderState.FILLED))
                    await asyncio.sleep(0)  # the answer now waits for the fills
                    await self.lose("OID-SELL-2")

                    await end(answer)
                    self.assertEqual(OrderState.FILLED, order.current_state)
                    await self.poll(executor, 3)

                    self.assert_placed(OID_SELL_2="1", OID_SELL_3="0.7")
                    await self.complete("OID-SELL-3")
                    await self.poll(executor)
                    self.assert_ended(executor, close_type)


class TestAnExitThatIsAlmostFilled(PositionOnAConnectorTestCase):
    """The tracker reports it as completed, whatever the exchange has said. One quantity step of it is missing."""
    ALMOST = "0.9999999999"
    REST = "0.0000000001"
    EXITS = {
        "take profit order": (CloseType.TAKE_PROFIT, "100", dict()),
        "close order": (CloseType.STOP_LOSS, "90", dict(take_profit=None)),
    }

    async def a_placed_exit(self, price, config, is_rest_tradable=True) -> PositionExecutor:
        """The order that closes the position is placed, and the exchange has not answered yet."""
        step = Decimal(self.REST)
        self.connect(ExchangePyBase, step=step)
        if is_rest_tradable:
            self.connector.trading_rules = {"ETH-USDT": TradingRule(
                "ETH-USDT", min_order_size=step, min_notional_size=Decimal("0"), min_base_amount_increment=step)}
        executor = await self.a_position(**config)
        self.price = Decimal(price)
        await self.poll(executor)
        self.assert_placed(OID_SELL_2="1")
        return executor

    async def an_exit(self, price, config, state, filled=ALMOST, is_rest_tradable=True) -> PositionExecutor:
        """The order that closes the position has filled this much and is in this state now."""
        executor = await self.a_placed_exit(price, config, is_rest_tradable)
        completed = MagicMock()
        listener = EventForwarder(completed)
        self.events.add_listener(MarketEvent.SellOrderCompleted, listener)
        await self.open("OID-SELL-2")
        self.fill("OID-SELL-2", filled)
        await self.update("OID-SELL-2", state)
        completed.assert_called_once()
        return executor

    async def test_what_a_failed_one_executed_counts_and_the_rest_is_closed(self):
        for name, (close_type, price, config) in self.EXITS.items():
            with self.subTest(name):
                executor = await self.an_exit(price, config, OrderState.FAILED)
                self.assertEqual(Decimal(self.REST), executor.amount_to_close)

                await self.poll(executor)

                self.assert_placed(OID_SELL_2="1", OID_SELL_3=self.REST)
                await self.complete("OID-SELL-3")
                await self.poll(executor)
                self.assert_placed(OID_SELL_2="1", OID_SELL_3=self.REST)
                self.assert_ended(executor, close_type)
                self.assertEqual(Decimal("1"), executor.close_filled_amount)

    async def test_a_rest_of_a_failed_one_that_is_too_small_to_trade_is_held(self):
        for name, (_, price, config) in self.EXITS.items():
            with self.subTest(name):
                executor = await self.an_exit(price, config, OrderState.FAILED, is_rest_tradable=False)

                await self.poll(executor)

                self.assert_placed(OID_SELL_2="1")
                self.assert_ended(
                    executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "1"), ("OID-SELL-2", self.ALMOST)])
                self.assertEqual(Decimal(self.REST), self.position_of(executor).net_amount_base)

    async def test_one_in_an_unknown_state_is_kept(self):
        """Its rest can still fill, so no other order closes it until the connector learns the end."""
        for name, (close_type, price, config) in self.EXITS.items():
            with self.subTest(name):
                executor = await self.an_exit(price, config, OrderState.PENDING_APPROVAL)

                await self.poll(executor, MANY_POLLS)
                self.assertNotEqual(RunnableStatus.TERMINATED, executor.status)
                self.assertEqual(Decimal(self.REST), executor.amount_to_close)
                self.assert_placed(OID_SELL_2="1")

                await self.update("OID-SELL-2", OrderState.CANCELED)
                await self.poll(executor)
                self.assert_placed(OID_SELL_2="1", OID_SELL_3=self.REST)
                await self.complete("OID-SELL-3")
                await self.poll(executor)
                self.assert_ended(executor, close_type)

    async def test_one_the_exchange_calls_filled_counts_in_full(self):
        """A normal completion: nothing is left to close, whether or not its last trade has arrived."""
        for name, (close_type, price, config) in self.EXITS.items():
            for filled in ("1", self.ALMOST):
                with self.subTest(name, filled=filled):
                    executor = await self.an_exit(price, config, OrderState.FILLED, filled=filled)
                    self.assertEqual(Decimal("0"), executor.amount_to_close)

                    await self.poll(executor)

                    self.assert_placed(OID_SELL_2="1")
                    self.assert_ended(executor, close_type)

    async def test_one_the_connector_has_let_go_of_counts_in_full_once_it_is_reported_completed(self):
        """The report does not come from the tracker then. It counts, as it does however much of the order is missing."""
        for name, (close_type, price, config) in self.EXITS.items():
            for state in (OrderState.OPEN, OrderState.CANCELED):
                with self.subTest(name, state=state):
                    executor = await self.a_placed_exit(price, config)
                    await self.open("OID-SELL-2")
                    self.fill("OID-SELL-2", self.ALMOST)
                    if state is OrderState.CANCELED:
                        await self.update("OID-SELL-2", state)
                    self.tracker._in_flight_orders.clear()
                    self.tracker._cached_orders.clear()
                    self.assertEqual(Decimal(self.REST), executor.amount_to_close)

                    self.report_completed("OID-SELL-2", base=self.ALMOST, quote="100")
                    self.assertEqual(Decimal("0"), executor.amount_to_close)
                    await self.poll(executor, 3)

                    self.assert_placed(OID_SELL_2="1")
                    self.assert_ended(executor, close_type)


class TestEveryFillIsRecordedOnce(PositionOnAConnectorTestCase):
    async def test_a_forced_stop_with_partly_filled_orders(self):
        """Neither the entry nor the take profit order is complete, and both have filled something."""
        def broken(executor):
            for order in executor._current_orders:
                order.order.to_json = MagicMock(side_effect=RuntimeError("this order cannot be serialised"))

        def gone(executor):
            self.tracker._in_flight_orders.clear()
            for order in executor._current_orders:
                executor.update_tracked_orders_with_order_id(order.order_id)

        for name, damage in {"intact": lambda _: None, "broken": broken, "gone": gone}.items():
            with self.subTest(name):
                self.connect(ExchangePyBase)
                executor = await self.a_position(filled="0.4", entry_state=OrderState.OPEN)
                await self.poll(executor)
                await self.open("OID-SELL-2")
                self.fill("OID-SELL-2", "0.3")
                damage(executor)

                executor.force_stop_with_position_hold()

                held = [("OID-BUY-1", "0.4"), ("OID-SELL-2", "0.3")]
                self.assert_ended(executor, CloseType.POSITION_HOLD, held=held)
                position = self.position_of(executor)
                self.assertEqual(Decimal("0.1"), position.net_amount_base)
                self.assertEqual(Decimal("0.08"), position.cum_fees_quote)

                executor.force_stop_with_position_hold()
                self.assert_ended(executor, CloseType.POSITION_HOLD, held=held)

    async def test_a_forced_stop_during_a_close_in_two_orders(self):
        executor = await self.a_position(take_profit=None)
        self.price = Decimal("90")
        await self.poll(executor)
        await self.open("OID-SELL-2")
        self.fill("OID-SELL-2", "0.3")
        await self.update("OID-SELL-2", OrderState.CANCELED)
        await self.poll(executor)
        await self.open("OID-SELL-3")
        self.fill("OID-SELL-3", "0.2")

        executor.force_stop_with_position_hold()

        self.assert_placed(OID_SELL_2="1", OID_SELL_3="0.7")
        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[
            ("OID-BUY-1", "1"), ("OID-SELL-2", "0.3"), ("OID-SELL-3", "0.2")])

    async def test_a_forced_stop_finds_an_order_whose_messages_were_missed(self):
        """The executor has only the ID of the take profit order. The connector knows of 0.3, and is only read."""
        async def not_confirmed(order_id):
            self.track(order_id)
            self.fill(order_id, "0.3")

        async def still_open(order_id):
            await self.open(order_id)
            self.fill(order_id, "0.3")

        async def not_found_once(order_id):
            await still_open(order_id)
            await self.tracker.process_order_not_found(order_id)

        async def cancelled(order_id):
            await still_open(order_id)
            await self.update(order_id, OrderState.CANCELED)

        async def lost(order_id):
            await still_open(order_id)
            await self.lose(order_id)

        for happens, is_cancelled_by_the_stop in (
                (not_confirmed, True), (still_open, True), (not_found_once, True), (cancelled, False), (lost, False)):
            with self.subTest(happens.__name__):
                self.connect(ExchangePyBase)
                executor = await self.a_position()
                await self.poll(executor)
                executor.unregister_events()
                await happens("OID-SELL-2")
                executor.register_events()
                self.assertIsNone(executor._take_profit_limit_order.order)
                before = self.tracker_state()

                executor.force_stop_with_position_hold()

                self.assert_ended(
                    executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "1"), ("OID-SELL-2", "0.3")])
                position = self.position_of(executor)
                self.assertEqual(Decimal("0.7"), position.net_amount_base)
                self.assertEqual(Decimal("0.08"), position.cum_fees_quote)
                self.assertEqual(before, self.tracker_state())
                self.assertEqual(int(is_cancelled_by_the_stop), self.strategy.cancel.call_count)

    async def test_a_forced_stop_finds_an_entry_and_a_close_order_whose_messages_were_missed(self):
        """The same for the other two orders of the executor. The stop comes before the next poll."""
        async def an_entry():
            executor = self.a_running_executor()
            await self.poll(executor)
            return executor, "OID-BUY-1"

        async def a_close_order():
            executor = await self.a_position(take_profit=None)
            self.price = Decimal("90")
            await self.poll(executor)
            self.assertEqual({"OID-SELL-2": OrderType.MARKET}, self.sell_order_types)
            return executor, "OID-SELL-2"

        cases = {
            an_entry: ([("OID-BUY-1", "0.3")], "0.3", "0.04"),
            a_close_order: ([("OID-BUY-1", "1"), ("OID-SELL-2", "0.3")], "0.7", "0.08"),
        }
        for place, (held, net_amount, fees) in cases.items():
            for is_lost in (False, True):
                with self.subTest(place.__name__, is_lost=is_lost):
                    self.connect(ExchangePyBase)
                    executor, order_id = await place()
                    executor.unregister_events()
                    await self.open(order_id)
                    self.fill(order_id, "0.3")
                    if is_lost:
                        await self.lose(order_id)
                    executor.register_events()
                    self.assertIsNone(executor._find_order(order_id).order)
                    before = self.tracker_state()

                    executor.force_stop_with_position_hold()

                    self.assert_ended(executor, CloseType.POSITION_HOLD, held=held)
                    position = self.position_of(executor)
                    self.assertEqual(Decimal(net_amount), position.net_amount_base)
                    self.assertEqual(Decimal(fees), position.cum_fees_quote)
                    self.assertEqual(before, self.tracker_state())

    async def test_a_forced_stop_without_a_fill_is_a_failure(self):
        executor = self.a_running_executor()
        await self.poll(executor)
        await self.open("OID-BUY-1")

        executor.force_stop_with_position_hold()

        self.assert_ended(executor, CloseType.FAILED)

    async def test_an_early_stop_that_keeps_the_position_holds_a_partly_filled_entry(self):
        executor = await self.a_position(filled="0.4", entry_state=OrderState.OPEN, take_profit=None)
        executor.early_stop(keep_position=True)
        await self.poll(executor)
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)

        self.assert_placed()
        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "0.4")])

        executor.early_stop()
        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "0.4")])

    async def test_an_entry_cancelled_after_a_partial_fill_is_not_placed_again(self):
        executor = await self.a_position(filled="0.4", entry_state=OrderState.CANCELED)

        await self.poll(executor, 3)

        self.assert_placed(OID_SELL_2="0.4")
        await self.complete("OID-SELL-2")
        await self.poll(executor)
        self.assert_ended(executor, CloseType.TAKE_PROFIT)

    async def test_a_fill_reported_after_the_entry_was_cancelled_is_the_position(self):
        """The connector finds the trade in the history of the exchange, and only sends the event."""
        executor = self.a_running_executor()
        await self.poll(executor)
        await self.open("OID-BUY-1")
        await self.update("OID-BUY-1", OrderState.CANCELED)

        self.fill_from_history("OID-BUY-1", Decimal("0.4"))
        self.fill_from_history("OID-BUY-1", Decimal("0.4"))  # the same trade once more
        await self.poll(executor, 3)

        self.assert_placed(OID_SELL_2="0.4")

    async def test_a_fill_reported_after_the_entry_was_replaced_is_the_position(self):
        """The replacement is cancelled, and no other entry follows it."""
        executor = self.a_running_executor()
        await self.poll(executor)
        await self.open("OID-BUY-1")
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        await self.open("OID-BUY-2")

        self.fill("OID-BUY-1", "0.4")
        await self.poll(executor)
        self.strategy.cancel.assert_called_once_with(
            connector_name="binance", trading_pair="ETH-USDT", order_id="OID-BUY-2")
        await self.update("OID-BUY-2", OrderState.CANCELED)
        await self.poll(executor, 3)

        self.assert_placed(OID_BUY_2="1", OID_SELL_3="0.4")
        await self.complete("OID-SELL-3")
        await self.poll(executor)
        self.assert_ended(executor, CloseType.TAKE_PROFIT)

    async def test_a_replacement_is_cancelled_although_its_creation_event_was_missed(self):
        """Not before the exchange has confirmed it: the connector may not be able to cancel it until then."""
        executor = self.a_running_executor()
        await self.poll(executor)
        await self.open("OID-BUY-1")
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        replacement = self.track("OID-BUY-2")
        self.fill("OID-BUY-1", "0.4")
        await self.poll(executor, 3)
        self.strategy.cancel.assert_not_called()

        replacement.current_state = OrderState.OPEN
        await self.poll(executor)

        self.strategy.cancel.assert_called_once_with(
            connector_name="binance", trading_pair="ETH-USDT", order_id="OID-BUY-2")
        await self.update("OID-BUY-2", OrderState.CANCELED)
        await self.poll(executor, 3)
        self.assert_placed(OID_BUY_2="1", OID_SELL_3="0.4")

    async def test_an_entry_reported_as_filled_after_its_cancel_is_not_placed_again(self):
        """The cancel came too late, and the trades have not arrived yet. The entry is the position all the same."""
        for is_replaced in (False, True):
            with self.subTest(is_replaced=is_replaced):
                self.connect(ExchangePyBase)
                executor = self.a_running_executor()
                await self.poll(executor)
                await self.open("OID-BUY-1")
                await self.update("OID-BUY-1", OrderState.CANCELED)
                placed = {}
                if is_replaced:
                    await self.poll(executor)
                    await self.open("OID-BUY-2")
                    placed["OID_BUY_2"] = "1"

                await self.update("OID-BUY-1", OrderState.FILLED)
                await self.poll(executor)
                if is_replaced:
                    self.strategy.cancel.assert_called_once_with(
                        connector_name="binance", trading_pair="ETH-USDT", order_id="OID-BUY-2")
                    await self.update("OID-BUY-2", OrderState.CANCELED)
                await self.poll(executor, 3)
                self.assert_placed(**placed)

                self.fill("OID-BUY-1", "1")
                await self.poll(executor)
                placed[f"OID_SELL_{len(placed) + 2}"] = "1"
                self.assert_placed(**placed)

    async def test_an_entry_only_events_tell_of_ends_with_its_cancel(self):
        """The executor never had the connector's order, only a fill of it and then the cancel."""
        with self.subTest("the close order waits for the cancel"):
            executor = self.a_running_executor(take_profit=None)
            await self.poll(executor)
            self.fill_from_history("OID-BUY-1", Decimal("0.4"))
            self.price = Decimal("90")
            await self.poll(executor)
            self.assert_placed()

            self.report_cancelled("OID-BUY-1")
            self.assert_placed(OID_SELL_2="0.4")
            await self.complete("OID-SELL-2")
            await self.poll(executor)
            self.assert_ended(executor, CloseType.STOP_LOSS)

        with self.subTest("the retries are used up"):
            self.connect(ExchangePyBase)
            executor = self.a_running_executor(take_profit=None)
            await self.poll(executor)
            self.fill_from_history("OID-BUY-1", Decimal("0.4"))
            executor._current_retries = executor._max_retries
            await self.poll(executor, 3)
            self.assertEqual(RunnableStatus.SHUTTING_DOWN, executor.status)

            self.report_cancelled("OID-BUY-1")
            await self.poll(executor)
            self.assert_placed()
            self.assert_ended(executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "0.4")])

    async def test_an_entry_the_executor_only_hears_of_when_it_is_complete(self):
        executor = self.a_running_executor()
        await self.poll(executor)
        self.report_completed("OID-BUY-1", base="1", quote="99")

        await self.poll(executor, 3)

        self.assert_placed(OID_SELL_2="1")
        self.assertEqual(Decimal("99"), executor.entry_price)

    async def test_a_completion_tells_more_than_the_order_the_executor_still_has(self):
        """The connector has dropped the order when it showed 0.4. The event says that all of it has filled."""
        executor = await self.a_position(filled="0.4", entry_state=OrderState.OPEN, take_profit=None)
        self.tracker._in_flight_orders.clear()
        for _ in range(2):
            self.report_completed("OID-BUY-1", base="1", quote="99")

        executor.force_stop_with_position_hold()

        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "1")])
        record = executor._held_position_orders[0]
        self.assertEqual("99", record["executed_amount_quote"])
        # Only the fee of the first fill is known, and it counts once.
        self.assertNotIn("cumulative_fee_paid_quote", record)
        self.assertEqual(0.04, record["known_fee_paid_quote"])

    async def test_a_completion_of_an_order_that_has_ended_counts(self):
        """The cancel came too late. The connector has let go of the order since, so only the event tells of it."""
        with self.subTest("take profit order"):
            executor = await self.a_position()
            await self.poll(executor)
            await self.open("OID-SELL-2")
            self.fill("OID-SELL-2", "0.3", price=Decimal("110"))
            await self.update("OID-SELL-2", OrderState.CANCELED)
            self.tracker._cached_orders.clear()
            for _ in range(2):
                self.report_completed("OID-SELL-2", base="1", quote="110")

            executor.force_stop_with_position_hold()

            self.assert_ended(
                executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "1"), ("OID-SELL-2", "1")])
            self.assertEqual("110", executor._held_position_orders[1]["executed_amount_quote"])
            self.assertEqual(Decimal("0"), self.position_of(executor).net_amount_base)

        with self.subTest("entry that was replaced"):
            self.connect(ExchangePyBase)
            executor = self.a_running_executor()
            await self.poll(executor)
            await self.open("OID-BUY-1")
            await self.update("OID-BUY-1", OrderState.CANCELED)
            await self.poll(executor)
            await self.open("OID-BUY-2")
            self.tracker._cached_orders.clear()
            self.report_completed("OID-BUY-1", base="1", quote="99")

            await self.poll(executor)
            self.strategy.cancel.assert_called_once_with(
                connector_name="binance", trading_pair="ETH-USDT", order_id="OID-BUY-2")
            await self.update("OID-BUY-2", OrderState.CANCELED)
            await self.poll(executor, 3)
            self.assert_placed(OID_BUY_2="1", OID_SELL_3="1")
            self.assertEqual(Decimal("99"), executor.entry_price)

    async def test_a_fill_of_the_entry_after_the_end_does_not_tie_the_profit_to_the_market(self):
        """The connector still finds the cancelled entry. The profit of an executor that has ended is a realized one."""
        with self.subTest("nothing was closed"):
            executor = self.a_running_executor()
            await self.poll(executor)
            await self.open("OID-BUY-1")
            executor.early_stop()
            await self.poll(executor)
            await self.update("OID-BUY-1", OrderState.CANCELED)
            await self.poll(executor)
            self.assert_ended(executor, CloseType.EARLY_STOP)

            self.fill("OID-BUY-1", "0.4")

            self.assertEqual(Decimal("0.4"), executor.open_filled_amount)
            self.assertEqual([Decimal("-0.04")] * 3, self.at_market_prices(lambda: executor.net_pnl_quote))  # the fee

        with self.subTest("the position was closed"):
            self.connect(ExchangePyBase)
            executor = await self.a_position(filled="0.9", entry_state=OrderState.CANCELED)
            await self.poll(executor)
            await self.open("OID-SELL-2")
            await self.update("OID-SELL-2", OrderState.CANCELED)
            await self.update("OID-SELL-2", OrderState.FILLED)
            await self.poll(executor)
            self.assert_ended(executor, CloseType.TAKE_PROFIT)

            self.fill("OID-BUY-1", "0.1", trade="LATE")

            self.assertEqual(Decimal("1"), executor.open_filled_amount)
            self.assertEqual([Decimal("110")] * 3, self.at_market_prices(lambda: executor.close_price))

    async def test_an_entry_whose_creation_event_was_missed_is_cancelled_by_a_stop(self):
        executor = self.a_running_executor()
        await self.poll(executor)
        await self.open_unannounced("OID-BUY-1")

        executor.early_stop()
        await self.poll(executor)
        self.strategy.cancel.assert_called_once()
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)

        self.assert_ended(executor, CloseType.EARLY_STOP)


class TestTakeProfitOrder(PositionOnAConnectorTestCase):
    async def test_a_renewal_waits_for_the_cancel(self):
        """Until the cancel is confirmed the old order can fill, so the new one is sized after it."""
        executor = await self.a_position(filled="0.4", entry_state=OrderState.OPEN)
        await self.poll(executor)
        await self.open("OID-SELL-2")
        await self.complete("OID-BUY-1")

        await self.poll(executor)
        self.strategy.cancel.assert_called_once_with(
            connector_name="binance", trading_pair="ETH-USDT", order_id="OID-SELL-2")
        await self.update("OID-SELL-2", OrderState.PENDING_CANCEL)
        await self.poll(executor, 3)
        self.strategy.cancel.assert_called_once()
        self.assert_placed(OID_SELL_2="0.4")

        self.fill("OID-SELL-2", "0.1")
        await self.update("OID-SELL-2", OrderState.CANCELED)
        await self.poll(executor)
        self.assert_placed(OID_SELL_2="0.4", OID_SELL_3="0.9")
        await self.complete("OID-SELL-3")
        await self.poll(executor)
        self.assert_ended(executor, CloseType.TAKE_PROFIT)

    async def test_it_is_cancelled_when_an_earlier_one_leaves_less_than_the_minimum(self):
        """0.05 is left. That is too small for another order, but the one in the book would sell 0.7."""
        for open_order in (self.open, self.open_unannounced):
            with self.subTest(open_order.__name__):
                self.connect(ExchangePyBase)
                executor = await self.a_position()
                await self.poll(executor)
                await self.open("OID-SELL-2")
                self.fill("OID-SELL-2", "0.3")
                await self.update("OID-SELL-2", OrderState.CANCELED)
                await self.poll(executor)
                await open_order("OID-SELL-3")
                self.strategy.cancel.assert_not_called()

                self.fill("OID-SELL-2", "0.65", trade="LATE")
                await self.poll(executor)
                self.strategy.cancel.assert_called_once_with(
                    connector_name="binance", trading_pair="ETH-USDT", order_id="OID-SELL-3")
                await self.update("OID-SELL-3", OrderState.CANCELED)
                await self.poll(executor, 3)
                self.assert_placed(OID_SELL_2="1", OID_SELL_3="0.7")

                self.expire(executor)
                await self.poll(executor)
                self.assert_placed(OID_SELL_2="1", OID_SELL_3="0.7")
                self.assert_ended(
                    executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "1"), ("OID-SELL-2", "0.95")])

    async def test_it_is_cancelled_without_a_price_when_an_earlier_one_has_filled_late(self):
        """0.4 is left, enough for another order, but the one in the book would sell 0.7. To cancel takes no price.

        The price of a maker order needs the best ask, and there is none when nobody sells.
        """
        def no_price(trading_pair, price_type):
            return Decimal("NaN")

        def only_a_bid(trading_pair, price_type):
            return Decimal("100") if price_type is PriceType.BestBid else Decimal("NaN")

        for order_type, get_price in ((OrderType.LIMIT, no_price), (OrderType.LIMIT_MAKER, only_a_bid)):
            with self.subTest(get_price.__name__):
                self.connect(ExchangePyBase)
                executor = await self.a_position(take_profit_order_type=order_type)
                await self.poll(executor)
                await self.open("OID-SELL-2")
                self.fill("OID-SELL-2", "0.3")
                await self.update("OID-SELL-2", OrderState.CANCELED)
                await self.poll(executor)
                await self.open("OID-SELL-3")
                get_usual_price = self.connector.get_price_by_type.side_effect
                self.connector.get_price_by_type.side_effect = get_price

                self.fill("OID-SELL-2", "0.3", trade="LATE")
                await self.poll(executor)
                self.strategy.cancel.assert_called_once_with(
                    connector_name="binance", trading_pair="ETH-USDT", order_id="OID-SELL-3")
                await self.update("OID-SELL-3", OrderState.CANCELED)

                self.connector.get_price_by_type.side_effect = get_usual_price
                await self.poll(executor, 3)
                self.assert_placed(OID_SELL_2="1", OID_SELL_3="0.7", OID_SELL_4="0.4")

    async def test_it_is_not_placed_again_when_an_ended_one_is_reported_as_filled(self):
        """The cancel came too late: the exchange says that all of it has filled. Its last trades have not arrived."""
        for is_replaced in (False, True):
            with self.subTest(is_replaced=is_replaced):
                self.connect(ExchangePyBase)
                executor = await self.a_position()
                await self.poll(executor)
                await self.open("OID-SELL-2")
                self.fill("OID-SELL-2", "0.3", price=Decimal("110"))
                await self.update("OID-SELL-2", OrderState.CANCELED)
                placed = {"OID_SELL_2": "1"}
                if is_replaced:
                    await self.poll(executor)
                    await self.open("OID-SELL-3")
                    placed["OID_SELL_3"] = "0.7"

                await self.update("OID-SELL-2", OrderState.FILLED)
                await self.poll(executor)
                if is_replaced:
                    self.strategy.cancel.assert_called_once_with(
                        connector_name="binance", trading_pair="ETH-USDT", order_id="OID-SELL-3")
                    await self.update("OID-SELL-3", OrderState.CANCELED)
                    await self.poll(executor)

                self.assert_placed(**placed)
                self.assert_ended(executor, CloseType.TAKE_PROFIT)
                self.assertEqual(Decimal("110"), executor.close_price)

    async def test_the_profit_is_realized_before_any_trade_of_the_filled_one_has_arrived(self):
        """It asked for 110 and has sold. What the market does afterwards does not change what that has earned."""
        executor = await self.a_position()
        await self.poll(executor)
        await self.open("OID-SELL-2")
        await self.update("OID-SELL-2", OrderState.CANCELED)
        await self.update("OID-SELL-2", OrderState.FILLED)
        await self.poll(executor)
        self.assert_placed(OID_SELL_2="1")
        self.assert_ended(executor, CloseType.TAKE_PROFIT)

        self.assertEqual([Decimal("110")] * 3, self.at_market_prices(lambda: executor.close_price))
        self.assertEqual([Decimal("9.96")] * 3, self.at_market_prices(lambda: executor.net_pnl_quote))

        # The connector still finds the order, so the trade that arrives now replaces the price it asked for.
        self.fill("OID-SELL-2", "1", price=Decimal("111"))
        self.assertEqual([Decimal("10.92")] * 3, self.at_market_prices(lambda: executor.net_pnl_quote))

    async def test_it_is_not_placed_again_when_only_an_event_says_that_it_has_filled(self):
        """The connector does not find the order, and trades of it are missing. It was for 1 at 110 all the same."""
        async def never_had_and_cancelled(order_id):
            self.fill_from_history(order_id, Decimal("0.3"), price=Decimal("110"))
            self.report_cancelled(order_id)

        async def never_had(order_id):
            self.fill_from_history(order_id, Decimal("0.3"), price=Decimal("110"))

        async def never_had_and_no_trade(order_id):
            self.report_cancelled(order_id)

        async def let_go_after_the_cancel(order_id):
            await self.open(order_id)
            self.fill(order_id, "0.3", price=Decimal("110"))
            await self.update(order_id, OrderState.CANCELED)
            self.tracker._cached_orders.clear()

        async def let_go_while_open(order_id):
            await self.open(order_id)
            self.fill(order_id, "0.3", price=Decimal("110"))
            self.tracker._in_flight_orders.clear()

        cases = {
            never_had_and_cancelled: ("0.3", "33"),
            never_had: ("0.3", "33"),
            never_had_and_no_trade: ("0", "0"),
            let_go_after_the_cancel: ("0.3", "33"),
            let_go_while_open: ("0.3", "33"),
        }
        for happens, (base, quote) in cases.items():
            with self.subTest(happens.__name__):
                self.connect(ExchangePyBase)
                executor = await self.a_position()
                await self.poll(executor)
                await happens("OID-SELL-2")
                self.report_completed("OID-SELL-2", base=base, quote=quote)

                await self.poll(executor, 3)

                self.assert_placed(OID_SELL_2="1")
                self.assert_ended(executor, CloseType.TAKE_PROFIT)
                self.assertEqual([Decimal("110")] * 3, self.at_market_prices(lambda: executor.close_price))

    async def test_only_the_rest_is_placed_while_trades_of_an_ended_one_are_missing(self):
        """The balance covered 0.4 of the position, and the last 0.1 of that has not arrived. That leaves 0.6."""
        executor = await self.a_position()
        self.hold_balance("0.4")
        await self.poll(executor)
        await self.open("OID-SELL-2")
        self.fill("OID-SELL-2", "0.3")
        await self.update("OID-SELL-2", OrderState.CANCELED)
        await self.update("OID-SELL-2", OrderState.FILLED)
        self.hold_balance("1000")

        await self.poll(executor)
        self.assert_placed(OID_SELL_2="0.4", OID_SELL_3="0.6")
        await self.open("OID-SELL-3")
        await self.poll(executor, 3)
        self.fill("OID-SELL-2", "0.1", trade="LATE")
        await self.poll(executor, 3)

        self.strategy.cancel.assert_not_called()
        self.assert_placed(OID_SELL_2="0.4", OID_SELL_3="0.6")
        await self.complete("OID-SELL-3")
        await self.poll(executor)
        self.assert_ended(executor, CloseType.TAKE_PROFIT)

    async def test_a_partial_fill_below_the_minimum_leaves_it_in_the_book(self):
        """It is still for exactly what is left to close."""
        executor = await self.a_position()
        await self.poll(executor)
        await self.open("OID-SELL-2")
        self.fill("OID-SELL-2", "0.95")

        await self.poll(executor, 3)

        self.strategy.cancel.assert_not_called()
        self.assert_placed(OID_SELL_2="1")

    async def test_a_partial_fill_of_the_order_itself_does_not_renew_it(self):
        executor = await self.a_position()
        await self.poll(executor)
        await self.open("OID-SELL-2")
        self.fill("OID-SELL-2", "0.5")

        await self.poll(executor, 3)

        self.strategy.cancel.assert_not_called()
        self.assert_placed(OID_SELL_2="1")

    async def test_it_does_not_close_what_the_entry_fills_afterwards(self):
        """The order was for a part of the entry. What the entry has filled since is closed as well."""
        executor = await self.a_position(filled="0.4", entry_state=OrderState.OPEN)
        await self.poll(executor)
        await self.complete("OID-SELL-2")
        self.fill("OID-BUY-1", "0.2", trade="LATE")
        await self.update("OID-BUY-1", OrderState.CANCELED)

        await self.poll(executor, 3)

        self.assert_placed(OID_SELL_2="0.4", OID_SELL_3="0.2")
        await self.complete("OID-SELL-3")
        await self.poll(executor)
        self.assert_ended(executor, CloseType.TAKE_PROFIT)

    async def test_a_position_closed_twice_on_a_perpetual_market_is_held(self):
        """The close order does not wait there for the cancel, and the take profit order fills as well."""
        executor = await self.a_position(connector_name=self.connect_perpetual())
        await self.poll(executor)
        await self.open("OID-SELL-2")
        self.price = Decimal("90")
        await self.poll(executor)
        self.assert_placed(OID_SELL_2="1", OID_SELL_3="1")

        await self.complete("OID-SELL-2")
        await self.complete("OID-SELL-3")
        await self.poll(executor)

        self.assert_placed(OID_SELL_2="1", OID_SELL_3="1")
        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[
            ("OID-BUY-1", "1"), ("OID-SELL-3", "1"), ("OID-SELL-2", "1")])
