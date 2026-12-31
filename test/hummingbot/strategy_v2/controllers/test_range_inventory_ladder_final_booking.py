"""HB-4.3: when the bot stops, the ladder books what its orders have filled after all of them have ended.

The core, the strategy with its orchestrator, the ladder with its files, the order executors, the order tracker and the
recorder are real. Only the exchange is a stand-in: a test says what it answers to a cancellation, and when it reports a
trade. Every trade is at a price of 100 and costs a fee of 0.04 USDT, unless a test says something else. A ladder starts
with 300 USDT and no ETH.
"""
import asyncio
import hashlib
import json
import os
import sys
import tempfile
from decimal import Decimal
from pathlib import Path
from test.hummingbot.strategy_v2.executors.order_executor.test_terminal_exposure import a_config
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from sqlalchemy import create_engine

_CTRL_DIR = Path(__file__).resolve().parents[4] / "controllers" / "market_making"
if str(_CTRL_DIR) not in sys.path:
    sys.path.insert(0, str(_CTRL_DIR))

from hummingbot.client.config.client_config_map import (  # noqa: E402
    ClientConfigMap,
    MarketDataCollectionConfigMap,
)
from hummingbot.client.config.config_helpers import ClientConfigAdapter  # noqa: E402
from hummingbot.connector.client_order_tracker import ClientOrderTracker  # noqa: E402
from hummingbot.connector.exchange_base import ExchangeBase  # noqa: E402
from hummingbot.connector.markets_recorder import MarketsRecorder  # noqa: E402
from hummingbot.connector.trading_rule import TradingRule  # noqa: E402
from hummingbot.core.clock import Clock, ClockMode  # noqa: E402
from hummingbot.core.data_type.cancellation_result import CancellationResult  # noqa: E402
from hummingbot.core.data_type.common import OrderType, TradeType  # noqa: E402
from hummingbot.core.data_type.in_flight_order import (  # noqa: E402
    InFlightOrder,
    OrderState,
    OrderUpdate,
    TradeUpdate,
)
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount, TradeFeeBase  # noqa: E402
from hummingbot.core.event.events import MarketEvent, OrderFilledEvent  # noqa: E402
from hummingbot.core.trading_core import TradingCore  # noqa: E402
from hummingbot.model.order import Order  # noqa: E402
from hummingbot.model.sql_connection_manager import SQLConnectionManager, SQLConnectionType  # noqa: E402
from hummingbot.strategy.strategy_v2_base import StrategyV2Base  # noqa: E402
from hummingbot.strategy_v2.controllers.controller_base import ControllerBase, ControllerConfigBase  # noqa: E402
from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator  # noqa: E402
from hummingbot.strategy_v2.executors.order_executor.data_types import ExecutionStrategy  # noqa: E402
from hummingbot.strategy_v2.executors.order_executor.order_executor import OrderExecutor  # noqa: E402
from hummingbot.strategy_v2.models.executor_actions import CreateExecutorAction  # noqa: E402
from hummingbot.strategy_v2.models.executors import CloseType  # noqa: E402

from range_inventory_ladder import RangeInventoryLadderConfig, RangeInventoryLadderController  # noqa: E402

BOOKED = {"result": "booked", "reason": None, "unresolved_orders": []}
NOTHING_TO_BOOK = {"result": "nothing_to_book", "reason": None, "unresolved_orders": []}


class StandInExchange(ExchangeBase):
    """It keeps its orders in the tracker of the real connectors. ``on_cancel`` is its answer to a cancellation."""
    name = "binance"
    ready = True
    trading_rules = {"ETH-USDT": TradingRule("ETH-USDT", min_base_amount_increment=Decimal("0.0001"))}

    def __init__(self, wallet):
        super().__init__()
        self._set_current_timestamp(1000.0)
        self._order_tracker = self.tracker = ClientOrderTracker(connector=self)
        self.wallet = wallet
        self.placed = {}  # order ID -> amount
        self.asked_to_cancel = []
        self.on_cancel = self.confirm
        self.fee = [TokenAmount("USDT", Decimal("0.04"))]  # of every trade
        self.fill_time = 1000.0
        self.is_closed = False
        self.on_closing = lambda: None

    @property
    def in_flight_orders(self):
        return self.tracker.active_orders

    @property
    def limit_orders(self):
        return [order.to_limit_order() for order in self.tracker.active_orders.values()]

    def get_balance(self, currency):
        return self.wallet.get(currency, Decimal("0"))

    get_available_balance = get_balance

    def get_price_by_type(self, trading_pair, price_type):
        return Decimal("105")

    def get_order_price_quantum(self, trading_pair, price):
        return Decimal("0.01")

    def get_order_size_quantum(self, trading_pair, order_size):
        return Decimal("0.0001")

    def supported_order_types(self):
        return [OrderType.LIMIT, OrderType.LIMIT_MAKER]

    def buy(self, trading_pair, amount, order_type=OrderType.LIMIT, price=Decimal("NaN"), **kwargs):
        return self.place(TradeType.BUY, trading_pair, amount, order_type, price)

    def sell(self, trading_pair, amount, order_type=OrderType.LIMIT, price=Decimal("NaN"), **kwargs):
        return self.place(TradeType.SELL, trading_pair, amount, order_type, price)

    def place(self, side, trading_pair, amount, order_type, price):
        order_id = f"OID-{len(self.placed) + 1}"
        self.placed[order_id] = amount
        self.tracker.start_tracking_order(InFlightOrder(
            client_order_id=order_id, trading_pair=trading_pair, order_type=order_type, trade_type=side,
            amount=amount, price=price, creation_timestamp=1000.0))
        self.update(order_id, OrderState.OPEN)
        return order_id

    def cancel(self, trading_pair, client_order_id):
        self.asked_to_cancel.append(client_order_id)
        self.on_cancel(client_order_id)
        return client_order_id

    async def cancel_all(self, timeout_seconds):
        order_ids = list(self.tracker.active_orders)
        for order_id in order_ids:
            self.cancel("ETH-USDT", order_id)
        return [CancellationResult(order_id, True) for order_id in order_ids]

    def stop(self, clock):
        """Like a real connector, it returns before its connections are closed."""
        asyncio.ensure_future(self.stop_network())

    async def stop_network(self):
        if not self.is_closed:
            self.is_closed = True
            self.on_closing()

    def confirm(self, order_id):
        self.update(order_id, OrderState.CANCELED)

    def ignore(self, order_id):
        """There is no answer, and the order stays open."""

    def fill_some_and_confirm(self, order_id):
        self.fill(order_id, "0.4")
        self.confirm(order_id)

    def update(self, order_id, new_state):
        """The exchange reports a new state of the order. The tracker takes note of it a moment later."""
        return self.tracker.process_order_update(OrderUpdate(
            trading_pair="ETH-USDT", update_timestamp=1000.0, new_state=new_state, client_order_id=order_id,
            exchange_order_id=f"E-{order_id}"))

    def fill(self, order_id, amount):
        """The exchange reports a trade of the order. The wallet has changed by then."""
        order, amount = self.tracker.all_fillable_orders[order_id], Decimal(amount)
        self.change_wallet(order.trade_type, amount)
        self.tracker.process_trade_update(TradeUpdate(
            trade_id=f"T{len(order.order_fills) + 1}-{order_id}", client_order_id=order_id,
            exchange_order_id=f"E-{order_id}", trading_pair="ETH-USDT", fill_timestamp=self.fill_time,
            fill_price=Decimal("100"), fill_base_amount=amount, fill_quote_amount=amount * 100,
            fee=AddedToCostTradeFee(flat_fees=self.fee)))

    def fill_from_history(self, order_id, amount):
        """A connector finds a purchase in the trade history, but no longer the order. It only sends the event."""
        amount = Decimal(amount)
        self.change_wallet(TradeType.BUY, amount)
        self.trigger_event(MarketEvent.OrderFilled, OrderFilledEvent(
            timestamp=1000.0, order_id=order_id, trading_pair="ETH-USDT", trade_type=TradeType.BUY,
            order_type=OrderType.LIMIT, price=Decimal("100"), amount=amount,
            trade_fee=AddedToCostTradeFee(flat_fees=self.fee), exchange_trade_id=f"H-{order_id}"))

    def change_wallet(self, side, amount):
        sign = 1 if side == TradeType.BUY else -1
        self.wallet["ETH"] += sign * amount
        self.wallet["USDT"] -= sign * amount * 100 + Decimal("0.04")


class ControllerWithAnAsyncStop(ControllerBase):
    """Like the liquidations monitor among the examples. It books nothing."""

    async def stop(self):
        await asyncio.sleep(0.1)
        super().stop()


class LadderStopTestCase(IsolatedAsyncioWrapperTestCase):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.wallet = {}
        self.refill_wallet()
        self.use_recorder()

        self.sleep = real_sleep = asyncio.sleep

        async def short_sleep(delay, result=None):
            return await real_sleep(delay / 20, result)

        faster = patch("asyncio.sleep", short_sleep)
        faster.start()
        self.addCleanup(faster.stop)

    def refill_wallet(self):
        """What a new ladder finds, or two of them."""
        self.wallet.update(ETH=Decimal("0"), USDT=Decimal("600"))

    def use_recorder(self):
        """It writes into a database in memory."""
        shared_instance = patch.object(MarketsRecorder, "_shared_instance", None)
        shared_instance.start()
        self.addCleanup(shared_instance.stop)
        engine = create_engine("sqlite:///:memory:")
        with patch("hummingbot.model.sql_connection_manager.create_engine", return_value=engine):
            manager = SQLConnectionManager(
                ClientConfigAdapter(ClientConfigMap()), SQLConnectionType.TRADE_FILLS, db_name="final_booking")
        self.addCleanup(manager.engine.dispose)
        MarketsRecorder(
            sql=manager, markets=[], config_file_path="ladder.yml", strategy_name="final_booking",
            market_data_collection=MarketDataCollectionConfigMap(market_data_collection_enabled=False))

    async def start_bot(self, *ladder_ids, prepare=lambda ladder: None) -> RangeInventoryLadderController:
        """
        A bot that runs, and its first ladder. It finds the wallet, the files and the database of the bot before it.
        The startup gate stays closed, so a ladder places no orders of its own.
        """
        self.exchange = StandInExchange(self.wallet)
        self.strategy = StrategyV2Base({"binance": self.exchange})
        self.strategy.markets = {"binance": {"ETH-USDT"}}
        self.strategy.late_fills_timeout = 0.2
        self.strategy._set_current_timestamp(1000.0)
        self.strategy.order_tracker._set_current_timestamp(1000.0)
        ladders = [self.a_ladder(ladder_id) for ladder_id in ladder_ids or ["ladder"]]
        for ladder in ladders:
            prepare(ladder)
            self.strategy.controllers[ladder.config.id] = ladder
        # A strategy makes its orchestrator after its controllers. It loads their positions from the database.
        self.strategy.executor_orchestrator = ExecutorOrchestrator(self.strategy)
        self.strategy.start(None, 1000.0)
        for ladder in ladders:
            await ladder.update_processed_data()  # it reads its files, or makes them
        return ladders[0]

    async def leave_an_order_open(self, ladder_id="ladder"):
        """A run that ends with an open order. 0.4 of it has filled and is booked."""
        self.refill_wallet()
        await self.start_bot(ladder_id)
        await self.a_rung(ladder_id)
        self.exchange.fill("OID-1", "0.4")
        await self.stop_without_an_answer()
        self.assert_on_disk("0.4", "259.96", fills=1, ladder_id=ladder_id)

    async def restart_bot(self, ladder_id="ladder", prepare=lambda ladder: None) -> RangeInventoryLadderController:
        """The next run. Its connector takes over the orders that the run before has left open."""
        tracker, placed = self.exchange.tracker, self.exchange.placed
        saved = {order_id: order.to_json() for order_id, order in tracker.all_updatable_orders.items()}

        def take_over(ladder):
            self.exchange.placed.update(placed)  # no other order gets the same ID
            self.exchange.tracker.restore_tracking_states(saved)
            prepare(ladder)

        return await self.start_bot(ladder_id, prepare=take_over)

    def without_a_price(self, ladder):
        """For start_bot: the ladder waits for a price, and reads its files only then."""
        self.exchange.get_price_by_type = lambda trading_pair, price_type: Decimal("NaN")

    def a_ladder(self, ladder_id) -> RangeInventoryLadderController:
        ladder = RangeInventoryLadderController(
            RangeInventoryLadderConfig(
                id=ladder_id,
                controller_name="range_inventory_ladder",
                controller_type="market_making",
                connector_name="binance",
                trading_pair="ETH-USDT",
                total_amount_quote=Decimal("300"),
                max_fund_value_quote=Decimal("1000"),
                buy_prices=[Decimal("100"), Decimal("95")],
                buy_amounts_pct=[Decimal("1"), Decimal("1")],
                sell_prices=[Decimal("110"), Decimal("115")],
                sell_amounts_pct=[Decimal("1"), Decimal("1")],
                min_order_quote=Decimal("5"),
                fee_rate=Decimal("0.01"),  # its estimate differs from every real fee here
                allow_absolute_state_file_name=True,
                state_file_name=str(self.directory / f"{ladder_id}.json"),
            ),
            self.strategy.market_data_provider,
            self.strategy.actions_queue,
        )
        ladder._emit_structured = MagicMock()  # it would write into the data folder
        return ladder

    @staticmethod
    def an_action(ladder_id, executor_id, side=TradeType.BUY) -> CreateExecutorAction:
        return CreateExecutorAction(controller_id=ladder_id, executor_config=a_config(
            id=executor_id, execution_strategy=ExecutionStrategy.LIMIT, price=Decimal("100"), side=side,
            level_id="buy_0" if side == TradeType.BUY else "sell_0"))

    async def a_rung(self, ladder_id="ladder", side=TradeType.BUY) -> OrderExecutor:
        """The executor of a level of the ladder, with its order for 1 ETH open on the exchange."""
        orchestrator = self.strategy.executor_orchestrator
        name = "rung" if side == TradeType.BUY else "sell rung"
        orchestrator.execute_action(self.an_action(ladder_id, f"{name} of {ladder_id}", side))
        executor = orchestrator.active_executors[ladder_id][-1]
        await self.wait_until(lambda: executor._order is not None and executor._order.is_open)
        return executor

    async def a_cycle(self, ladder):
        """What the strategy and the ladder do again and again while the bot runs."""
        self.strategy.update_executors_info()
        await ladder.update_processed_data()

    async def stop_without_an_answer(self):
        """The exchange does not answer the cancellation, and the executors are stopped by force."""
        self.exchange.on_cancel = self.exchange.ignore
        self.strategy.max_executors_close_attempts = 2
        await self.strategy.on_stop()

    def once_the_executors_have_stopped(self, report, *args):
        """The exchange reports something when no order is open any more, and the stop waits for late trades."""
        stop_executors = self.strategy.executor_orchestrator.stop

        async def stop(attempts):
            await stop_executors(attempts)
            self.assertEqual({}, self.exchange.tracker.active_orders)
            asyncio.get_running_loop().call_later(0.05, report, *args)

        self.strategy.executor_orchestrator.stop = stop

    async def interrupt(self, stop):
        stop.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await stop

    async def wait_until(self, condition):
        async def poll():
            while not condition():
                await self.sleep(0.01)

        await asyncio.wait_for(poll(), 5)

    def full_disk(self, file_name, failures=float("inf")):
        """The new version of this file cannot be put in its place, always or only the first few times."""
        replace, attempts = os.replace, []

        def replace_or_fail(source, target, **kwargs):
            if Path(target).name == file_name:
                attempts.append(target)
                if len(attempts) <= failures:
                    raise OSError("the disk is full")
            replace(source, target, **kwargs)

        return patch("os.replace", replace_or_fail)

    def files(self, ladder_id="ladder"):
        """The state and the purse journal, byte by byte."""
        return [(self.directory / name).read_bytes() for name in (f"{ladder_id}.json", f"{ladder_id}.purse.json")]

    def read(self, ladder_id="ladder"):
        return [json.loads(content) for content in self.files(ladder_id)]

    def running_totals(self, ladder_id="ladder"):
        """Base, quote, fees and number of fills by the purse journal, or an empty list if it has none yet."""
        _, journal = self.read(ladder_id)
        return [(Decimal(total["base_delta_cum"]), Decimal(total["quote_delta_cum"]), Decimal(total["fees_quote_cum"]),
                 total["fills_seen"]) for total in journal["records"] if total["kind"] == "fills_rollup"]

    def assert_on_disk(self, base, quote, fills, ladder_id="ladder"):
        """What the ladder owns by its state. The running total of its purse journal says the same."""
        state, _ = self.read(ladder_id)
        base, quote = Decimal(base), Decimal(quote)
        self.assertEqual((base, quote), (Decimal(state["owned_base"]), Decimal(state["owned_quote"])))
        fees = 300 - quote - base * 100  # every trade is at a price of 100, so nothing else can be missing
        self.assertEqual([(base, quote - 300, fees, fills)] if fills else [], self.running_totals(ladder_id))

    def assert_in_the_database(self, ladder_id, base, fee="0.04"):
        """The rows of the only executor of the ladder and of its position. All of it was bought."""
        recorder, quote, fee = MarketsRecorder.get_instance(), Decimal(base) * 100, Decimal(fee)
        self.assertEqual(  # the row of an executor has floating point numbers
            [(float(quote), float(fee), CloseType.POSITION_HOLD)],
            [(float(executor.filled_amount_quote), float(executor.cum_fees_quote), executor.close_type)
             for executor in recorder.get_executors_by_controller(ladder_id)])
        self.assertEqual(
            [("BUY", Decimal(base), quote, fee)],
            [(position.side, position.amount, position.volume_traded_quote, position.cum_fees_quote)
             for position in recorder.get_positions_by_controller(ladder_id)])

    @staticmethod
    def with_numbers(orders):
        return [{key: Decimal(value) if key.startswith(("filled_", "booked_")) else value
                 for key, value in order.items()} for order in orders]


class TestWhatTheLadderBooks(LadderStopTestCase):
    async def test_a_fill_after_the_stop_began_and_before_the_cancellation_is_confirmed(self):
        await self.start_bot()
        await self.a_rung()
        self.assert_on_disk("0", "300", fills=0)
        self.exchange.on_cancel = self.exchange.fill_some_and_confirm

        await self.strategy.on_stop()

        self.assertEqual({"ladder": BOOKED}, self.strategy.controller_bookings)
        self.assert_on_disk("0.4", "259.96", fills=1)

    async def test_a_fill_that_is_reported_after_the_cancellation(self):
        """The executor and its position are stored by then, and their rows get the fill as well."""
        for way in ("fill", "fill_from_history"):
            with self.subTest(way=way):
                self.refill_wallet()
                await self.start_bot(way)
                await self.a_rung(way)
                self.once_the_executors_have_stopped(getattr(self.exchange, way), "OID-1", "0.4")

                await self.strategy.on_stop()

                self.assertEqual({way: BOOKED}, self.strategy.controller_bookings)
                self.assert_on_disk("0.4", "259.96", fills=1, ladder_id=way)
                self.assert_in_the_database(way, "0.4")

    async def test_a_late_fill_that_turns_a_position_goes_into_the_same_row(self):
        await self.start_bot()
        self.wallet["ETH"] = Decimal("1")
        await self.a_rung()
        await self.a_rung(side=TradeType.SELL)
        self.exchange.fill("OID-1", "0.3")
        self.once_the_executors_have_stopped(self.exchange.fill, "OID-2", "0.5")

        await self.strategy.on_stop()

        positions = MarketsRecorder.get_instance().get_positions_by_controller("ladder")
        self.assertEqual([("SELL", Decimal("0.2"))], [(position.side, position.amount) for position in positions])

    async def test_a_sale(self):
        ladder = await self.start_bot()
        purchase = await self.a_rung()
        self.exchange.fill("OID-1", "1")
        self.exchange.update("OID-1", OrderState.FILLED)
        await self.wait_until(lambda: purchase.is_closed)
        await self.a_cycle(ladder)
        self.assert_on_disk("1", "199.96", fills=1)
        await self.a_rung(side=TradeType.SELL)
        self.exchange.on_cancel = self.exchange.fill_some_and_confirm

        await self.strategy.on_stop()

        self.assertEqual({"ladder": BOOKED}, self.strategy.controller_bookings)
        self.assert_on_disk("0.6", "239.92", fills=2)
        before = self.files()
        booking = ladder.book_late_fills(ladder.executors_info, ladder.unresolved_orders)
        self.assertEqual(NOTHING_TO_BOOK, booking)
        self.assertEqual(before, self.files())

    async def test_a_fee_that_cannot_be_converted_is_named(self):
        """R10 keeps SOL in the report even without an exchange rate. Only USDT reduces quote."""
        sol, usdt = TokenAmount("SOL", Decimal("0.001")), TokenAmount("USDT", Decimal("0.04"))
        for ladder_id, fee_rate, fee, quote, booked_fee in (
                ("nothing-is-known", "0.01", [sol], "260", "0"),
                ("a-part-is-known", "0.01", [sol, usdt], "259.96", "0.04"),
                ("there-is-no-estimate", "0", [sol, usdt], "259.96", "0.04"),
                ("nothing-is-known-or-estimated", "0", [sol], "260", "0"),
        ):
            with self.subTest(ladder_id), \
                    patch.object(TradeFeeBase, "_get_exchange_rate", side_effect=ValueError("no rate")):
                self.refill_wallet()
                ladder = await self.start_bot(ladder_id)
                ladder.config.fee_rate = Decimal(fee_rate)
                executor = await self.a_rung(ladder_id)
                self.exchange.fee = fee
                self.exchange.on_cancel = self.exchange.fill_some_and_confirm

                await self.strategy.on_stop()

                self.assertEqual({ladder_id: BOOKED}, self.strategy.controller_bookings)
                self.assertEqual({item.token: str(item.amount) for item in fee},
                                 executor.get_custom_info()["native_fees"])
                progress = self.read(ladder_id)[0]["booked_fill_progress"][executor.config.id]
                self.assertEqual({"SOL": "0.001", "USDT": booked_fee}, progress["native_fees"])
                self.assertEqual(Decimal(booked_fee), Decimal(progress["fees"]))
                self.assert_on_disk("0.4", quote, fills=1, ladder_id=ladder_id)
                before = self.files(ladder_id)
                self.assertEqual(
                    NOTHING_TO_BOOK,
                    ladder.book_late_fills(ladder.executors_info, ladder.unresolved_orders))
                self.assertEqual(before, self.files(ladder_id))

                for _ in range(2):
                    self.assertNotIn("unavailable_fees", self.read(ladder_id)[0])
                    self.assert_on_disk("0.4", quote, fills=1, ladder_id=ladder_id)
                    await self.start_bot(ladder_id)
                    await self.strategy.on_stop()
                    self.assertEqual({ladder_id: NOTHING_TO_BOOK}, self.strategy.controller_bookings)

    async def test_what_was_booked_before_the_stop_is_not_booked_again(self):
        ladder = await self.start_bot()
        await self.a_rung()
        self.exchange.fill("OID-1", "0.1")
        await self.a_cycle(ladder)
        self.assert_on_disk("0.1", "289.96", fills=1)
        self.exchange.on_cancel = self.exchange.fill_some_and_confirm

        await self.strategy.on_stop()

        self.assertEqual({"ladder": BOOKED}, self.strategy.controller_bookings)
        self.assert_on_disk("0.5", "249.92", fills=2)

    async def test_nothing_to_book(self):
        """Without an order, and with one that was cancelled before it filled. The files stay as they are."""
        for has_order in (False, True):
            with self.subTest(has_order=has_order):
                await self.start_bot()
                if has_order:
                    await self.a_rung()
                before = self.files()

                await self.strategy.on_stop()

                self.assertEqual({"ladder": NOTHING_TO_BOOK}, self.strategy.controller_bookings)
                self.assertEqual(["OID-1"] if has_order else [], self.exchange.asked_to_cancel)
                running = json.loads(before[0])
                self.assertTrue(running.pop("run")["id"])
                self.assertEqual(running, self.read()[0])
                self.assertEqual(before[1], self.files()[1])

    async def test_the_next_start_goes_on_with_the_same_amounts(self):
        await self.start_bot()
        await self.a_rung()
        self.exchange.on_cancel = self.exchange.fill_some_and_confirm
        await self.strategy.on_stop()
        before, _ = self.read()

        for _ in range(2):
            await self.start_bot()
            self.assert_on_disk("0.4", "259.96", fills=1)
            await self.strategy.on_stop()

            self.assertEqual({"ladder": NOTHING_TO_BOOK}, self.strategy.controller_bookings)
            self.assert_on_disk("0.4", "259.96", fills=1)
            state, journal = self.read()
            for key in ("initialized_timestamp", "seed_value_quote"):
                self.assertEqual(before[key], state[key])
            self.assertEqual(
                ["opening_epoch"], [record["kind"] for record in journal["records"] if "epoch" in record["kind"]])

    async def test_a_ladder_that_was_stopped_while_the_bot_ran_on(self):
        """Its own stop books what it knows, as it always did. What its order fills after that comes at the end."""
        ladder = await self.start_bot()
        await self.a_rung()
        self.exchange.fill("OID-1", "0.1")
        self.strategy.update_executors_info()
        ladder.stop()
        await self.wait_until(ladder.control_loop_task.done)
        self.assert_on_disk("0.1", "289.96", fills=1)
        self.exchange.on_cancel = self.exchange.fill_some_and_confirm

        await self.strategy.on_stop()

        self.assertEqual({"ladder": BOOKED}, self.strategy.controller_bookings)
        self.assert_on_disk("0.5", "249.92", fills=2)

    async def test_an_executor_is_archived_only_when_the_ladder_has_booked_it(self):
        """No report has it after that. A ladder that was stopped alone does not book what fills after its own stop."""
        for ladder_id, is_stopped_alone in (("runs", False), ("stopped-alone", True)):
            with self.subTest(ladder_id):
                self.refill_wallet()
                ladder = await self.start_bot(ladder_id)
                executor = await self.a_rung(ladder_id)
                if is_stopped_alone:
                    ladder.stop()
                    await self.wait_until(ladder.control_loop_task.done)
                executor.early_stop()
                await self.wait_until(lambda: executor.is_closed)
                self.exchange.fill("OID-1", "0.4")
                self.strategy.update_executors_info()
                if not is_stopped_alone:
                    await ladder.update_processed_data()

                self.strategy.closed_executors_buffer = 0
                self.strategy._set_current_timestamp(2000.0)  # it does not wait for a late fill any more
                orchestrator = self.strategy.executor_orchestrator
                orchestrator.execute_actions(self.strategy.store_actions_proposal())

                self.assertEqual([executor] if is_stopped_alone else [], orchestrator.active_executors[ladder_id])
                await self.strategy.on_stop()
                self.assertEqual(
                    {ladder_id: BOOKED if is_stopped_alone else NOTHING_TO_BOOK}, self.strategy.controller_bookings)
                self.assert_on_disk("0.4", "259.96", fills=1, ladder_id=ladder_id)
                self.assert_in_the_database(ladder_id, "0.4")

    async def test_a_fee_that_cannot_be_converted_outlasts_the_executor(self):
        """Archival and final booking must leave the single native booking intact."""
        sol, usdt = TokenAmount("SOL", Decimal("0.001")), TokenAmount("USDT", Decimal("0.04"))
        for ladder_id, fee, quote, booked_fee in (
                ("a-part-is-known", [sol, usdt], "259.96", "0.04"),
                ("nothing-is-known", [sol], "260", "0"),
        ):
            with self.subTest(ladder_id), \
                    patch.object(TradeFeeBase, "_get_exchange_rate", side_effect=ValueError("no rate")):
                self.refill_wallet()
                ladder = await self.start_bot(ladder_id)
                ladder.config.fee_rate = Decimal("0")
                executor = await self.a_rung(ladder_id)
                self.exchange.fee = fee
                self.exchange.fill("OID-1", "0.4")
                executor.early_stop()
                await self.wait_until(lambda: executor.is_closed)
                await self.a_cycle(ladder)
                self.assert_on_disk("0.4", quote, fills=1, ladder_id=ladder_id)
                progress = self.read(ladder_id)[0]["booked_fill_progress"][executor.config.id]
                self.assertEqual({"SOL": "0.001", "USDT": booked_fee}, progress["native_fees"])
                self.assertEqual(Decimal(booked_fee), Decimal(progress["fees"]))
                self.strategy.closed_executors_buffer = 0
                self.strategy._set_current_timestamp(2000.0)  # it does not wait for a late fill any more
                orchestrator = self.strategy.executor_orchestrator
                orchestrator.execute_actions(self.strategy.store_actions_proposal())
                self.assertEqual([], orchestrator.active_executors[ladder_id])
                await self.a_cycle(ladder)
                self.assertEqual({}, self.read(ladder_id)[0]["booked_fill_progress"])

                await self.strategy.on_stop()

                self.assertEqual({ladder_id: NOTHING_TO_BOOK}, self.strategy.controller_bookings)
                self.assert_on_disk("0.4", quote, fills=1, ladder_id=ladder_id)
                self.assertNotIn("unavailable_fees", self.read(ladder_id)[0])
                before = self.files(ladder_id)
                self.assertEqual(NOTHING_TO_BOOK, ladder.book_late_fills([], []))
                self.assertEqual(before, self.files(ladder_id))

    async def test_only_a_missing_native_fee_needs_an_estimate(self):
        for archived in (False, True):
            ladder_id = f"unknown-{archived}"
            with self.subTest(archived=archived):
                self.refill_wallet()
                ladder = await self.start_bot(ladder_id)
                executor = await self.a_rung(ladder_id)
                self.exchange.fee = []
                self.exchange.fill("OID-1", "0.4")
                executor.early_stop()
                await self.wait_until(lambda: executor.is_closed)
                self.assertIsNone(executor.get_custom_info()["native_fees"])
                if archived:
                    await self.a_cycle(ladder)
                    self.strategy.closed_executors_buffer = 0
                    self.strategy._set_current_timestamp(2000.0)
                    orchestrator = self.strategy.executor_orchestrator
                    orchestrator.execute_actions(self.strategy.store_actions_proposal())
                    self.assertEqual([], orchestrator.active_executors[ladder_id])
                    await self.a_cycle(ladder)
                    self.assertEqual({}, self.read(ladder_id)[0]["booked_fill_progress"])
                await self.strategy.on_stop()
                self.assert_on_disk("0.4", "259.6", fills=1, ladder_id=ladder_id)
                self.assertEqual([executor.config.id], self.strategy.controller_bookings[ladder_id]["unavailable_fees"])
                self.assertEqual(Decimal("0.4"), Decimal(self.read(ladder_id)[0]["unavailable_fees"][executor.config.id]))


class TestAnOrderThatIsLeftOpen(LadderStopTestCase):
    async def test_its_partial_fill_is_booked_and_the_next_start_names_it(self):
        await self.start_bot()
        await self.a_rung()
        self.exchange.fill("OID-1", "0.4")

        await self.stop_without_an_answer()

        booking = self.strategy.controller_bookings["ladder"]
        self.assertEqual(("booked", None), (booking["result"], booking["reason"]))
        self.assertEqual(
            [{"connector": "binance", "order_id": "OID-1", "executor_id": "rung of ladder",
              "filled_base": Decimal("0.4"), "filled_quote": Decimal("40"), "trade_ids": ["T1-OID-1"],
              "booked_base": Decimal("0.4"), "booked_quote": Decimal("40"), "booked_fees": Decimal("0.04")}],
            self.with_numbers(booking["unresolved_orders"]))
        self.assert_on_disk("0.4", "259.96", fills=1)
        self.assertEqual(booking["unresolved_orders"], self.read()[0]["unresolved_orders"])

        with self.assertLogs(RangeInventoryLadderController.logger(), "WARNING") as logs:
            ladder = await self.start_bot()

        self.assertEqual(1, len([line for line in logs.output if "OID-1" in line]))
        ladder._emit_structured.assert_any_call(
            "range_ladder_orders_left_open", orders=booking["unresolved_orders"])
        self.assert_on_disk("0.4", "259.96", fills=1)
        self.assertEqual(booking["unresolved_orders"], self.read()[0]["unresolved_orders"])

        await self.strategy.on_stop()  # the connector does not know the order, and nothing shows that it has ended

        self.assertEqual(
            {"ladder": {**NOTHING_TO_BOOK, "unresolved_orders": booking["unresolved_orders"]}},
            self.strategy.controller_bookings)
        self.assertEqual(booking["unresolved_orders"], self.read()[0]["unresolved_orders"])
        self.assert_on_disk("0.4", "259.96", fills=1)

    async def test_the_next_stop_keeps_it_until_something_shows_how_it_has_ended(self):
        """An untracked order needs a recorded end or failure. A creation or partial fill proves neither."""
        await self.leave_an_order_open()
        left_open = self.strategy.controller_bookings["ladder"]["unresolved_orders"]
        self.assertEqual(["OID-1"], [order["order_id"] for order in left_open])

        for last_status, expected in (
                (None, left_open), ("BuyOrderCreated", left_open), ("OrderFilled", left_open),
                ("OrderFailure", [])):
            with self.subTest(last_status=last_status):
                if last_status is not None:
                    self.record_the_order("OID-1", last_status)
                with self.assertLogs(RangeInventoryLadderController.logger(), "WARNING") as logs:
                    ladder = await self.start_bot()
                    self.assertEqual([], ladder.create_actions_proposal())
                    self.assertIn("waiting for owner", ladder.to_format_status()[0])
                    await self.strategy.on_stop()

                self.assertEqual(
                    {"ladder": {**NOTHING_TO_BOOK, "unresolved_orders": expected}}, self.strategy.controller_bookings)
                self.assertEqual(expected, self.read()[0]["unresolved_orders"])
                self.assertEqual(1, sum("waiting for owner" in line and "OID-1" in line for line in logs.output)
                                 if expected else sum("by the database it has ended" in line for line in logs.output))
                self.assert_on_disk("0.4", "259.96", fills=1)

    async def test_a_recorded_cancel_allows_a_clean_start(self):
        await self.leave_an_order_open()
        self.record_the_order("OID-1", "OrderCancelled")
        ladder = await self.start_bot()
        self.assertIsNone(ladder._waiting_reason())
        await self.strategy.on_stop()
        self.assertEqual([], self.read()[0]["unresolved_orders"])
        self.assert_on_disk("0.4", "259.96", fills=1)

    @staticmethod
    def record_the_order(order_id, last_status):
        with MarketsRecorder.get_instance().sql_manager.get_new_session() as session, session.begin():
            session.merge(Order(
                id=order_id, config_file_path="ladder.yml", strategy="final_booking", market="binance",
                symbol="ETH-USDT", base_asset="ETH", quote_asset="USDT", creation_timestamp=1000000,
                order_type="LIMIT", amount=Decimal("1"), price=Decimal("100"), last_status=last_status,
                last_update_timestamp=1000000, exchange_order_id=f"E-{order_id}"))

    async def test_the_next_stop_keeps_it_as_long_as_the_connector_follows_it(self):
        """The connector takes over an open and a lost order from the run before, but no executor does."""
        for ladder_id in ("open", "lost"):
            with self.subTest(ladder_id):
                self.refill_wallet()
                await self.start_bot(ladder_id)
                await self.a_rung(ladder_id)
                self.exchange.fill("OID-1", "0.4")
                await self.stop_without_an_answer()
                left_open = self.strategy.controller_bookings[ladder_id]["unresolved_orders"]
                self.assertEqual(["OID-1"], [order["order_id"] for order in left_open])
                tracker = self.exchange.tracker
                if ladder_id == "lost":
                    for _ in range(tracker.lost_order_count_limit + 1):
                        await tracker.process_order_not_found("OID-1")
                    self.assertEqual(["OID-1"], list(tracker.lost_orders))
                saved = {order_id: order.to_json() for order_id, order in tracker.all_updatable_orders.items()}

                for does_it_end, expected in ((False, left_open), (True, [])):
                    await self.start_bot(
                        ladder_id, prepare=lambda ladder: self.exchange.tracker.restore_tracking_states(saved))
                    if does_it_end:
                        await self.exchange.update("OID-1", OrderState.CANCELED)

                    await self.strategy.on_stop()

                    self.assertEqual(
                        {ladder_id: {**NOTHING_TO_BOOK, "unresolved_orders": expected}},
                        self.strategy.controller_bookings)
                    self.assertEqual(expected, self.read(ladder_id)[0]["unresolved_orders"])
                    self.assert_on_disk("0.4", "259.96", fills=1, ladder_id=ladder_id)

    async def test_it_is_named_although_nothing_of_it_has_filled(self):
        await self.start_bot()
        await self.a_rung()

        await self.stop_without_an_answer()

        booking = self.strategy.controller_bookings["ladder"]
        self.assertEqual(("nothing_to_book", None), (booking["result"], booking["reason"]))
        order, = self.with_numbers(booking["unresolved_orders"])
        self.assertEqual(("OID-1", 0, 0), (order["order_id"], order["filled_base"], order["booked_base"]))
        self.assertEqual(booking["unresolved_orders"], self.read()[0]["unresolved_orders"])
        self.assert_on_disk("0", "300", fills=0)

    async def test_the_fills_of_the_order_before_it_are_booked_too(self):
        """A legacy executor's final report covers both the failed order and its replacement."""
        executor = await self.a_rung_with_a_replacement()

        await self.stop_without_an_answer()

        booking = self.strategy.controller_bookings["ladder"]
        self.assertEqual(("booked", None), (booking["result"], booking["reason"]))
        order, = self.with_numbers(booking["unresolved_orders"])
        self.assertEqual(("OID-2", executor.config.id), (order["order_id"], order["executor_id"]))
        self.assertEqual((Decimal("0.2"), Decimal("0.5")), (order["filled_base"], order["booked_base"]))
        self.assert_on_disk("0.5", "249.92", fills=1)

    async def a_rung_with_a_replacement(self) -> OrderExecutor:
        await self.start_bot()
        executor = await self.a_rung()
        self.exchange.fill("OID-1", "0.3")
        self.exchange.update("OID-1", OrderState.FAILED)
        await self.wait_until(lambda: "OID-2" in self.exchange.placed and executor._order.is_open)
        self.exchange.fill("OID-2", "0.2")
        return executor

    async def test_the_same_information_booked_twice_changes_nothing(self):
        ladder = await self.start_bot()
        await self.a_rung()
        self.exchange.fill("OID-1", "0.4")
        await self.stop_without_an_answer()
        first, before = self.strategy.controller_bookings["ladder"], self.files()

        second = ladder.finish(ladder.executors_info, ladder.unresolved_orders)

        self.assertEqual("booked", first["result"])
        self.assertEqual({**first, "result": "nothing_to_book"}, second)
        self.assertEqual(before, self.files())


class TestAnOrderOfTheRunBefore(LadderStopTestCase):
    """An earlier order books on observation and again at shutdown only for new fills."""

    async def test_a_sale(self):
        ladder = await self.start_bot()
        purchase = await self.a_rung()
        self.exchange.fill("OID-1", "1")
        self.exchange.update("OID-1", OrderState.FILLED)
        await self.wait_until(lambda: purchase.is_closed)
        await self.a_cycle(ladder)
        await self.a_rung(side=TradeType.SELL)
        self.exchange.fill("OID-2", "0.4")
        await self.stop_without_an_answer()
        self.assert_on_disk("0.6", "239.92", fills=2)

        await self.restart_bot()
        self.exchange.fill("OID-2", "0.2")
        await self.strategy.on_stop()

        self.assertEqual("booked", self.strategy.controller_bookings["ladder"]["result"])
        self.assert_on_disk("0.4", "259.88", fills=3)

    async def test_a_fee_that_cannot_be_converted(self):
        await self.leave_an_order_open()
        await self.restart_bot()
        self.exchange.fee = [TokenAmount("SOL", Decimal("0.001"))]

        with patch.object(TradeFeeBase, "_get_exchange_rate", side_effect=ValueError("no rate")):
            self.exchange.fill("OID-1", "0.2")
            await self.strategy.on_stop()

        self.assertNotIn("unavailable_fees", self.strategy.controller_bookings["ladder"])
        self.assert_on_disk("0.6", "239.96", fills=2)
        progress = self.read()[0]["booked_fill_progress"]["rung of ladder"]
        self.assertEqual("0.001", progress["native_fees"]["SOL"])

    async def test_first_fill_after_restart_without_a_fee_is_marked_as_an_estimate(self):
        await self.start_bot()
        executor = await self.a_rung()
        await self.stop_without_an_answer()
        ladder = await self.restart_bot()
        self.exchange.fee = []
        self.exchange.fill("OID-1", "0.2")
        for _ in range(2):
            await self.a_cycle(ladder)
            self.assert_on_disk("0.2", "279.8", fills=1)
            self.assertEqual([], ladder.create_actions_proposal())
        await self.strategy.on_stop()
        booking = self.strategy.controller_bookings["ladder"]
        self.assertEqual("nothing_to_book", booking["result"])
        self.assertEqual([executor.config.id], booking["unavailable_fees"])
        self.assertEqual(Decimal("0.2"), Decimal(self.read()[0]["unavailable_fees"][executor.config.id]))
        self.assert_on_disk("0.2", "279.8", fills=1)

    async def test_a_loss_that_the_ledger_has_taken_from_the_wallet_is_not_booked_again(self):
        """A live booking must precede any cut of the purse."""
        for ladder_id, expiry in (("credit", 600), ("no-credit-any-more", 0)):
            with self.subTest(ladder_id):
                def prepare(ladder):
                    self.wallet["USDT"] = Decimal("259.96")
                    ladder.config.ledger_overclaim_reanchor_seconds = 0
                    ladder.config.reanchor_offset_expiry_seconds = expiry

                await self.leave_an_order_open(ladder_id)
                ladder = await self.restart_bot(ladder_id, prepare)
                self.exchange.fill("OID-1", "0.2")
                for _ in range(2):
                    await self.a_cycle(ladder)
                state, _ = self.read(ladder_id)
                self.assertEqual(("0.6", "239.92"), (state["owned_base"], state["owned_quote"]))

                await self.strategy.on_stop()

                self.assertEqual("nothing_to_book", self.strategy.controller_bookings[ladder_id]["result"])
                self.assert_on_disk("0.6", "239.92", fills=2, ladder_id=ladder_id)

    async def test_a_withdrawal_that_the_ledger_has_followed_does_not_pay_for_a_later_fill(self):
        """The correction of the ledger has the first new fill and a withdrawal in it. What the order fills after that
        comes on top, whether the credit for the correction has expired or not."""
        for ladder_id, expiry in (("credit", 600), ("no-credit-any-more", 0)):
            with self.subTest(ladder_id):
                await self.leave_an_order_open(ladder_id)
                ladder = await self.restart_bot(ladder_id, self.with_a_wallet_of("USDT", "259.96", expiry))
                self.exchange.fill("OID-1", "0.1")
                self.wallet["USDT"] -= 30
                await self.assert_corrected(ladder, "0.5", "219.92")
                self.exchange.fill_time = self.strategy.market_data_provider.time() + 1
                self.exchange.fill("OID-1", "0.2")

                await self.strategy.on_stop()

                self.assertEqual("booked", self.strategy.controller_bookings[ladder_id]["result"])
                self.assertEqual(Decimal("199.88"), self.wallet["USDT"])
                self.assert_owned(ladder_id, "0.7", "199.88")
                self.assertEqual(  # the journal has the trades, and the withdrawal in a record of its own
                    [(Decimal("0.7"), Decimal("-70.12"), Decimal("0.12"), 3)], self.running_totals(ladder_id))
                before = self.files(ladder_id)
                self.assertEqual("nothing_to_book", ladder.book_late_fills([], [])["result"])
                self.assertEqual(before, self.files(ladder_id))

    async def test_base_that_was_taken_out_does_not_pay_for_a_later_sale(self):
        for ladder_id, expiry in (("credit", 600), ("no-credit-any-more", 0)):
            with self.subTest(ladder_id):
                self.refill_wallet()
                ladder = await self.start_bot(ladder_id)
                purchase = await self.a_rung(ladder_id)
                self.exchange.fill("OID-1", "1")
                self.exchange.update("OID-1", OrderState.FILLED)
                await self.wait_until(lambda: purchase.is_closed)
                await self.a_cycle(ladder)
                await self.a_rung(ladder_id, side=TradeType.SELL)
                self.exchange.fill("OID-2", "0.4")
                await self.stop_without_an_answer()
                self.assert_on_disk("0.6", "239.92", fills=2, ladder_id=ladder_id)
                ladder = await self.restart_bot(ladder_id, self.with_a_wallet_of("ETH", "0.6", expiry))
                self.exchange.fill("OID-2", "0.1")
                self.wallet["ETH"] -= Decimal("0.2")
                await self.assert_corrected(ladder, "0.3", "249.88")
                self.exchange.fill_time = self.strategy.market_data_provider.time() + 1
                self.exchange.fill("OID-2", "0.2")

                await self.strategy.on_stop()

                self.assertEqual("booked", self.strategy.controller_bookings[ladder_id]["result"])
                self.assertEqual(Decimal("0.1"), self.wallet["ETH"])
                self.assert_owned(ladder_id, "0.1", "269.84")

    def with_a_wallet_of(self, asset, amount, expiry):
        """For restart_bot: the wallet has no more of the asset than the ladder. The ladder follows a loss at once, and
        the credit for that expires after so many seconds."""
        def prepare(ladder):
            self.wallet[asset] = Decimal(amount)
            ladder.config.ledger_overclaim_reanchor_seconds = 0
            ladder.config.fill_settle_grace_seconds = 0
            ladder.config.reanchor_offset_expiry_seconds = expiry

        return prepare

    def assert_owned(self, ladder_id, base, quote):
        state, _ = self.read(ladder_id)
        self.assertEqual(
            (Decimal(base), Decimal(quote)), (Decimal(state["owned_base"]), Decimal(state["owned_quote"])))

    async def assert_corrected(self, ladder, base, quote):
        for _ in range(2):
            await self.a_cycle(ladder)
        self.assert_owned(ladder.config.id, base, quote)

    async def test_a_fee_is_converted_when_the_fill_is_reported(self):
        """The recorder converts a third-token fee. The purse does not debit either asset."""
        def rate(value):
            answer = {"side_effect": ValueError("no rate")} if value is None else {"return_value": Decimal(value)}
            return patch.object(TradeFeeBase, "_get_exchange_rate", **answer)

        for ladder_id, at_the_fill, at_the_stop, quote, is_known in (
                ("another-rate", "2", "5", "239.96", True),
                ("no-rate-any-more", "2", None, "239.96", True),
                ("no-rate-at-first", None, "2", "239.96", False)):
            with self.subTest(ladder_id):
                await self.leave_an_order_open(ladder_id)
                await self.restart_bot(ladder_id)
                self.exchange.fee = [TokenAmount("SOL", Decimal("0.02"))]
                with rate(at_the_fill):
                    self.exchange.fill("OID-1", "0.2")

                with rate(at_the_stop):
                    await self.strategy.on_stop()

                booking = self.strategy.controller_bookings[ladder_id]
                self.assertNotIn("unavailable_fees", booking)
                self.assert_on_disk("0.6", quote, fills=2, ladder_id=ladder_id)
                # The rows have the known part of a fee, as those of a running executor do
                self.assert_in_the_database(ladder_id, "0.6", fee="0.08" if is_known else "0.04")

    async def test_reseed_defers_and_books_each_fill_while_the_order_stays_open(self):
        await self.leave_an_order_open()
        for amount, quote, count in (("0.6", "239.92", 2), ("0.8", "219.88", 3)):
            ladder = await self.restart_bot(
                prepare=lambda ladder: setattr(ladder.config, "reseed_fund_from_wallet_once", True))
            self.exchange.fill("OID-1", "0.2")
            await self.a_cycle(ladder)
            self.assertEqual([], ladder.create_actions_proposal())
            await self.strategy.on_stop()
            booking = self.strategy.controller_bookings["ladder"]
            self.assertEqual("nothing_to_book", booking["result"])
            entry, = booking["unresolved_orders"]
            self.assertEqual(Decimal(amount), Decimal(entry["booked_base"]))
            self.assertEqual(count, len(entry["trade_ids"]))
            self.assertNotIn("last_reseed_token", self.read()[0])
            self.assert_on_disk(amount, quote, fills=count)

    async def test_an_entry_that_cannot_be_read_is_set_aside(self):
        await self.leave_an_order_open()
        state, _ = self.read()
        unreadable = {"order_id": "OID-9", "filled_base": "?"}
        state["unresolved_orders"].append(unreadable)
        (self.directory / "ladder.json").write_text(json.dumps(state))

        with self.assertLogs(RangeInventoryLadderController.logger(), "ERROR") as logs:
            await self.restart_bot()
        self.assertEqual(1, len([line for line in logs.output if "OID-9" in line]))
        self.exchange.fill("OID-1", "0.2")
        await self.strategy.on_stop()

        state, _ = self.read()
        self.assertEqual(["OID-1"], [order["order_id"] for order in state["unresolved_orders"]])
        self.assertEqual([unreadable], state["unreadable_orders"])
        self.assert_on_disk("0.6", "239.92", fills=2)

    async def test_a_ladder_that_never_had_a_price_books_it_too(self):
        """It has not read its state before the stop. The connector can have let go of the order by then."""
        for ladder_id, left_open in (("still-open", ["OID-1"]), ("gone", [])):
            with self.subTest(ladder_id):
                await self.leave_an_order_open(ladder_id)
                await self.restart_bot(ladder_id, prepare=self.without_a_price)
                await self.sleep(0.01)  # its control loop begins
                self.exchange.fill("OID-1", "0.2")
                if not left_open:
                    await self.exchange.update("OID-1", OrderState.CANCELED)
                    self.exchange.tracker._cached_orders.clear()

                await self.strategy.on_stop()

                booking = self.strategy.controller_bookings[ladder_id]
                self.assertEqual(("booked", None), (booking["result"], booking["reason"]))
                self.assertEqual(left_open, [order["order_id"] for order in booking["unresolved_orders"]])
                self.assertEqual(booking["unresolved_orders"], self.read(ladder_id)[0]["unresolved_orders"])
                self.assert_on_disk("0.6", "239.92", fills=2, ladder_id=ladder_id)

    async def test_a_state_that_cannot_be_read_at_the_stop(self):
        """It stays where it is. The next start sets it aside, as it always did."""
        await self.leave_an_order_open()
        _, journal = self.files()
        (self.directory / "ladder.json").write_bytes(b"{broken")
        await self.start_bot(prepare=self.without_a_price)

        await self.strategy.on_stop()

        booking = self.strategy.controller_bookings["ladder"]
        self.assertEqual(("failed", []), (booking["result"], booking["unresolved_orders"]))
        self.assertIn("the state could not be read (JSONDecodeError(", booking["reason"])
        self.assertEqual([b"{broken", journal], self.files())

    async def test_a_new_ladder_that_never_had_a_price(self):
        await self.start_bot(prepare=self.without_a_price)

        await self.strategy.on_stop()

        self.assertEqual({"ladder": NOTHING_TO_BOOK}, self.strategy.controller_bookings)
        self.assertEqual([], list(self.directory.iterdir()))


class TestTheStepsOfAStop(LadderStopTestCase):
    async def test_every_step_comes_after_the_ones_that_it_relies_on(self):
        ladder = await self.start_bot()
        executor = await self.a_rung()
        orchestrator, market_data = self.strategy.executor_orchestrator, self.strategy.market_data_provider
        stop_executors, stop_market_data, book = orchestrator.stop, market_data.stop, ladder.on_stop
        steps = []

        def note(step):
            has_loop_ended, open_orders = ladder.control_loop_task.done(), list(self.exchange.in_flight_orders)
            steps.append((step, has_loop_ended, executor.is_closed, open_orders))

        async def noted_stop(attempts):
            note("executors")
            await stop_executors(attempts)

        orchestrator.stop = noted_stop
        ladder.on_stop = lambda: (note("hook"), book())
        market_data.stop = lambda: (note("market data"), stop_market_data())
        self.assertFalse(ladder.control_loop_task.done())

        await self.strategy.on_stop()

        self.assertEqual(
            [("executors", True, False, ["OID-1"]), ("hook", True, True, []), ("market data", True, True, [])], steps)

    async def test_the_last_hook_runs_once_however_the_loop_has_ended(self):
        released = asyncio.Event()
        self.addCleanup(released.set)

        async def hang():
            await asyncio.Event().wait()

        async def survive_the_first_cancellation():
            try:
                await released.wait()
            except asyncio.CancelledError:
                await released.wait()

        ways = {
            "it-ends": {},
            "it-raised-an-error": {"on_start": AsyncMock(side_effect=RuntimeError("broken"))},
            "it-never-started": {"start": Mock()},
            "it-hangs": {"control_task": hang},
            "it-goes-on": {"control_task": survive_the_first_cancellation},
        }
        for way, changes in ways.items():
            with self.subTest(way=way):
                def prepare(ladder):
                    for name, change in {"on_stop": Mock(side_effect=ladder.on_stop), **changes}.items():
                        setattr(ladder, name, change)

                released.clear()
                self.refill_wallet()
                ladder = await self.start_bot(way, prepare=prepare)
                await self.a_rung(way)
                self.strategy.controller_stop_timeout = 0.2
                self.exchange.on_cancel = self.exchange.fill_some_and_confirm

                await self.strategy.on_stop()

                ladder.on_stop.assert_called_once_with()
                self.assertEqual({way: BOOKED}, self.strategy.controller_bookings)
                self.assert_on_disk("0.4", "259.96", fills=1, ladder_id=way)
                loop = ladder.control_loop_task
                self.assertEqual(way != "it-goes-on", loop is None or loop.done())

                released.set()
                if loop is not None:
                    await self.wait_until(loop.done)
                await self.strategy.on_stop()  # a second stop does not book again
                ladder.on_stop.assert_called_once_with()

    async def test_no_action_is_carried_out_once_the_stop_has_begun(self):
        def prepare(ladder):
            async def last_task():
                await ladder.terminated.wait()
                await ladder.send_actions([self.an_action("ladder", "too late")])

            ladder.control_task = last_task

        ladder = await self.start_bot(prepare=prepare)
        await ladder.send_actions([self.an_action("ladder", "in time")])
        await self.wait_until(lambda: "OID-1" in self.exchange.placed)

        await self.strategy.on_stop()

        self.assertEqual(1, ladder.actions_queue.qsize())
        self.assertEqual(["OID-1"], list(self.exchange.placed))

    async def test_an_executor_places_no_order_while_the_control_loops_end(self):
        """Neither its first one, nor another one in place of an order that has just failed."""
        async def hang():
            await asyncio.Event().wait()

        for ladder_id, placed in (("no-order-yet", []), ("its-order-fails", ["OID-1"])):
            with self.subTest(ladder_id):
                await self.start_bot(ladder_id, prepare=lambda ladder: setattr(ladder, "control_task", hang))
                self.strategy.controller_stop_timeout = 0.3  # an executor looks for something to do every 0.05 seconds
                if placed:
                    await self.a_rung(ladder_id)
                    asyncio.get_running_loop().call_later(0.05, self.exchange.update, "OID-1", OrderState.FAILED)
                else:
                    self.strategy.executor_orchestrator.execute_action(self.an_action(ladder_id, "too late"))

                await self.strategy.on_stop()

                self.assertEqual(placed, list(self.exchange.placed))
                self.assertEqual({}, self.exchange.tracker.active_orders)
                self.assertEqual({ladder_id: NOTHING_TO_BOOK}, self.strategy.controller_bookings)

    async def test_a_controller_with_an_asynchronous_stop(self):
        await self.start_bot()
        other = self.strategy.controllers["other"] = ControllerWithAnAsyncStop(
            ControllerConfigBase(id="other", controller_name="other", controller_type="generic"),
            self.strategy.market_data_provider, self.strategy.actions_queue)
        other.set_startup_gate(self.strategy._startup_gate)
        other.on_stop = Mock(side_effect=lambda: self.assertTrue(other.control_loop_task.done()))
        other.start()

        await self.strategy.on_stop()

        other.on_stop.assert_called_once_with()
        self.assertEqual({"ladder": NOTHING_TO_BOOK, "other": NOTHING_TO_BOOK}, self.strategy.controller_bookings)

    async def test_a_stop_that_is_interrupted_while_the_orders_are_cancelled(self):
        """The orders are still open, so nothing is booked before the next stop."""
        await self.start_bot()
        await self.a_rung()
        self.exchange.on_cancel = self.exchange.ignore
        stop = asyncio.ensure_future(self.strategy.on_stop())
        await self.wait_until(lambda: self.exchange.asked_to_cancel)
        await self.interrupt(stop)
        self.assertEqual({}, self.strategy.controller_bookings)
        self.exchange.fill_some_and_confirm("OID-1")

        await self.strategy.on_stop()

        self.assertEqual({"ladder": BOOKED}, self.strategy.controller_bookings)
        self.assert_on_disk("0.4", "259.96", fills=1)

    async def test_a_stop_that_is_interrupted_while_it_waits_for_late_fills(self):
        """The executors are gone, and the process may be gone next. What is known by then is booked."""
        ladder = await self.start_bot()
        ladder.on_stop = Mock(side_effect=ladder.on_stop)
        await self.a_rung()
        self.strategy.late_fills_timeout = 60
        stop = asyncio.ensure_future(self.strategy.on_stop())
        await self.wait_until(lambda: self.strategy.executor_orchestrator.active_executors == {})
        self.exchange.fill("OID-1", "0.4")
        await self.interrupt(stop)
        self.assertEqual({"ladder": BOOKED}, self.strategy.controller_bookings)

        self.strategy.late_fills_timeout = 0.2
        await self.strategy.on_stop()

        ladder.on_stop.assert_called_once_with()
        self.assert_on_disk("0.4", "259.96", fills=1)


class TestABookingThatFails(LadderStopTestCase):
    async def stop_with_a_fill(self):
        await self.a_rung()
        self.exchange.on_cancel = self.exchange.fill_some_and_confirm
        await self.strategy.on_stop()

    def assert_no_leftovers(self):
        self.assertEqual([], [path.name for path in self.directory.iterdir() if path.suffix == ".tmp"])

    async def test_the_state_cannot_be_written(self):
        """The journal must not say more than the state, so both files stay as they were."""
        await self.start_bot()
        before = self.files()

        with self.full_disk("ladder.json"):
            await self.stop_with_a_fill()

        self.assertEqual(
            {"ladder": {"result": "failed", "unresolved_orders": [],
                        "reason": "the state could not be written (OSError('the disk is full'))"}},
            self.strategy.controller_bookings)
        self.assertEqual(before, self.files())
        self.assert_on_disk("0", "300", fills=0)
        self.assert_no_leftovers()

    async def test_the_purse_journal_cannot_be_written(self):
        await self.start_bot()
        _, journal_before = self.files()

        with self.full_disk("ladder.purse.json"):
            await self.stop_with_a_fill()

        self.assertEqual(
            {"ladder": {"result": "failed", "unresolved_orders": [],
                        "reason": "the purse journal lacks what was booked last (purse_save_failed)"}},
            self.strategy.controller_bookings)
        self.assertEqual(journal_before, self.files()[1])
        state, journal = self.read()
        self.assertEqual("0.4", state["owned_base"])
        self.assertEqual(["opening_epoch"], [record["kind"] for record in journal["records"]])
        self.assert_no_leftovers()

    async def test_a_file_that_can_be_written_the_second_time(self):
        """There is no next cycle that would try again, so the last booking does."""
        for ladder_id, file_name in (("first", "first.json"), ("second", "second.purse.json")):
            with self.subTest(file_name=file_name):
                self.refill_wallet()
                await self.start_bot(ladder_id)

                with self.full_disk(file_name, failures=1):
                    await self.a_rung(ladder_id)
                    self.exchange.on_cancel = self.exchange.fill_some_and_confirm
                    await self.strategy.on_stop()

                self.assertEqual({ladder_id: BOOKED}, self.strategy.controller_bookings)
                self.assert_on_disk("0.4", "259.96", fills=1, ladder_id=ladder_id)

    async def test_one_ladder_that_fails_does_not_keep_the_other_from_booking(self):
        def full_disk(ladder, executor):
            return self.full_disk(f"{ladder.config.id}.json")

        def broken_hook(ladder, executor):
            return patch.object(ladder, "on_stop", side_effect=RuntimeError("broken"))

        def unreadable_executor(ladder, executor):
            return patch.object(executor, "get_custom_info", side_effect=RuntimeError("broken"))

        faults = (
            (full_disk, "the state could not be written (OSError('the disk is full'))"),
            (broken_hook, "RuntimeError('broken')"),
            (unreadable_executor, "executor rung of bad-2 cannot be read: RuntimeError('broken')"),
        )
        for number, (fault, reason) in enumerate(faults):
            with self.subTest(fault=fault.__name__):
                bad, good = f"bad-{number}", f"good-{number}"
                self.refill_wallet()
                ladder = await self.start_bot(bad, good)
                executor = await self.a_rung(bad)
                await self.a_rung(good)
                self.exchange.on_cancel = self.exchange.fill_some_and_confirm
                market_data = self.strategy.market_data_provider
                market_data.stop = Mock(side_effect=market_data.stop)

                with fault(ladder, executor):
                    await self.strategy.on_stop()

                self.assertEqual(
                    {bad: {"result": "failed", "reason": reason, "unresolved_orders": []}, good: BOOKED},
                    self.strategy.controller_bookings)
                self.assert_on_disk("0", "300", fills=0, ladder_id=bad)
                self.assert_on_disk("0.4", "259.96", fills=1, ladder_id=good)
                market_data.stop.assert_called_once_with()


class TestTheRecordOfTheStop(LadderStopTestCase):
    """The core stops the bot. What the ladder has booked is in its record, and the same is in the files."""

    def setUp(self):
        super().setUp()
        for target in ("hummingbot.core.trading_core.RateOracle", "hummingbot.core.connector_manager.RateOracle"):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def start_core(self, ladder_id="ladder") -> TradingCore:
        """A core that runs the strategy, and a ladder with an open order."""
        self.refill_wallet()
        await self.start_bot(ladder_id)
        core = self.a_core()
        self.executor = await self.a_rung(ladder_id)
        return core

    def a_core(self) -> TradingCore:
        """Its clock does not tick. But when it lets go of the strategy, that one has no time any more, as always."""
        with patch("hummingbot.core.gateway.gateway_http_client.GatewayHttpClient.start_monitor"):
            core = TradingCore(ClientConfigMap(), Path("no_scripts"))
        core._gateway_monitor = None
        core.KILL_TIMEOUT = core.CANCEL_CONFIRMATION_TIMEOUT = core.LATE_FILLS_TIMEOUT = 0.2
        core.connector_manager.connectors["binance"] = self.exchange
        core.clock = Clock(ClockMode.REALTIME)
        core.clock.add_iterator(self.exchange)
        core.clock.add_iterator(self.strategy)
        core.clock.__enter__()
        core.strategy = self.strategy
        core._strategy_running = True
        return core

    def assert_recorded(self, core, booking, base, quote, fills, ladder_id="ladder"):
        self.assertEqual({ladder_id: booking}, core.stop_record.to_dict()["bookings"])
        self.assert_on_disk(base, quote, fills=fills, ladder_id=ladder_id)
        self.assertEqual(booking["unresolved_orders"], self.read(ladder_id)[0].get("unresolved_orders") or [])

    async def test_a_fill_while_the_strategy_cancels_the_order(self):
        core = await self.start_core()
        self.exchange.on_cancel = self.exchange.fill_some_and_confirm

        self.assertTrue(await core.shutdown())

        self.assert_recorded(core, BOOKED, "0.4", "259.96", fills=1)
        self.assertEqual([], core.stop_record.to_dict()["errors"])

    async def test_an_order_that_is_left_open(self):
        core = await self.start_core()
        self.exchange.fill("OID-1", "0.4")
        self.exchange.on_cancel = self.exchange.ignore
        self.strategy.max_executors_close_attempts = 2

        self.assertTrue(await core.shutdown())

        booking = core.stop_record.to_dict()["bookings"]["ladder"]
        self.assertEqual(("booked", None), (booking["result"], booking["reason"]))
        order, = self.with_numbers(booking["unresolved_orders"])
        self.assertEqual(
            ("OID-1", Decimal("0.4"), Decimal("0.4")), (order["order_id"], order["filled_base"], order["booked_base"]))
        self.assert_recorded(core, booking, "0.4", "259.96", fills=1)
        self.assertEqual(
            [{"connector": "binance", "order_id": "OID-1"}], core.stop_record.to_dict()["in_flight_orders"])

    async def test_a_fill_after_the_strategy_has_stopped(self):
        """The ladder books it all the same, once, and its rows in the database have it too."""
        def while_the_core_waits_for_late_fills(core):
            close_down = core.close_down

            async def close_down_with_a_late_fill():
                self.assertEqual(NOTHING_TO_BOOK, self.the_booking(core))
                asyncio.get_running_loop().call_later(0.05, self.exchange.fill, "OID-1", "0.4")
                await close_down()

            core.close_down = close_down_with_a_late_fill

        def while_the_connector_is_closed(core):
            def fill():
                self.assertEqual(NOTHING_TO_BOOK, self.the_booking(core))
                self.exchange.fill("OID-1", "0.4")

            self.exchange.on_closing = fill

        for prepare in (
                self.fill_while_the_core_cancels_the_order, while_the_core_waits_for_late_fills,
                while_the_connector_is_closed):
            with self.subTest(prepare.__name__):
                ladder_id = prepare.__name__
                core = await self.start_core(ladder_id)
                prepare(core)

                self.assertTrue(await core.shutdown())

                self.assertEqual([], core.stop_record.to_dict()["errors"])
                self.assert_recorded(core, BOOKED, "0.4", "259.96", fills=1, ladder_id=ladder_id)
                self.assert_in_the_database(ladder_id, "0.4")
                self.assertNotIn(  # the connector is gone, and the executor may go too
                    self.executor._fill_order_forwarder, self.exchange.get_listeners(MarketEvent.OrderFilled))

    def fill_while_the_core_cancels_the_order(self, core):
        """The strategy gets no answer, so it leaves the order open."""
        self.exchange.on_cancel = self.exchange.ignore
        self.strategy.max_executors_close_attempts = 2
        cancel_all = self.exchange.cancel_all

        async def cancel_all_with_an_answer(timeout):
            self.assertEqual("OID-1", self.the_booking(core)["unresolved_orders"][0]["order_id"])
            self.exchange.on_cancel = self.exchange.fill_some_and_confirm
            return await cancel_all(timeout)

        self.exchange.cancel_all = cancel_all_with_an_answer

    @staticmethod
    def the_booking(core):
        booking, = core.stop_record.bookings.values()
        return booking

    async def test_a_position_that_cannot_be_written_the_first_time(self):
        """The next step of the stop tries it again, so its row does not say less than the trades."""
        core = await self.start_core()
        self.fill_while_the_core_cancels_the_order(core)
        recorder, attempts = MarketsRecorder.get_instance(), []
        store = recorder.update_or_store_position

        def store_the_second_time(position):
            attempts.append(position.amount)
            if len(attempts) == 1:
                raise OSError("the database is locked")
            return store(position)

        with patch.object(recorder, "update_or_store_position", store_the_second_time):
            self.assertTrue(await core.shutdown())

        self.assertEqual([Decimal("0.4")] * 2, attempts)
        self.assert_recorded(core, BOOKED, "0.4", "259.96", fills=1)
        self.assert_in_the_database("ladder", "0.4")

    async def test_what_an_order_of_the_run_before_fills_is_booked_once(self):
        """Whenever that is. The run before has booked 0.4 of it, and no executor has it now. The rows of the executor
        that it had and of its position get the fill once as well."""
        def fill():
            self.exchange.fill("OID-1", "0.2")

        def while_the_bot_runs(core):
            fill()

        def while_the_core_cancels_it(core):
            self.exchange.on_cancel = lambda order_id: (fill(), self.exchange.confirm(order_id))

        def while_the_core_waits_for_late_fills(core):
            close_down = core.close_down

            async def close_down_with_a_late_fill():
                asyncio.get_running_loop().call_later(0.05, fill)
                await close_down()

            core.close_down = close_down_with_a_late_fill

        def while_the_connector_is_closed(core):
            self.exchange.on_closing = fill

        for prepare in (while_the_bot_runs, while_the_core_cancels_it, while_the_core_waits_for_late_fills,
                        while_the_connector_is_closed):
            with self.subTest(prepare.__name__):
                ladder_id = prepare.__name__
                await self.leave_an_order_open(ladder_id)
                self.assert_in_the_database(ladder_id, "0.4")
                ladder = await self.restart_bot(ladder_id)
                self.assertIn(
                    ladder._earlier_fill_forwarder, self.exchange.get_listeners(MarketEvent.OrderFilled))
                core = self.a_core()
                prepare(core)

                self.assertTrue(await core.shutdown())

                self.assertEqual([], core.stop_record.to_dict()["errors"])
                self.assert_recorded(core, BOOKED, "0.6", "239.92", fills=2, ladder_id=ladder_id)
                self.assert_in_the_database(ladder_id, "0.6", fee="0.08")
                self.assertNotIn(  # the connector is gone, and the ladder may go too
                    ladder._earlier_fill_forwarder, self.exchange.get_listeners(MarketEvent.OrderFilled))

                await self.start_bot(ladder_id)
                await self.strategy.on_stop()
                self.assertEqual({ladder_id: NOTHING_TO_BOOK}, self.strategy.controller_bookings)
                self.assert_on_disk("0.6", "239.92", fills=2, ladder_id=ladder_id)
                self.assert_in_the_database(ladder_id, "0.6", fee="0.08")

    async def test_the_first_fill_of_an_order_of_the_run_before(self):
        """The executor ended without a trade, and there is no position yet."""
        await self.start_bot()
        await self.a_rung()
        await self.stop_without_an_answer()
        recorder = MarketsRecorder.get_instance()
        self.assertEqual([], recorder.get_positions_by_controller("ladder"))
        self.assertNotEqual(
            [CloseType.POSITION_HOLD],
            [executor.close_type for executor in recorder.get_executors_by_controller("ladder")])
        await self.restart_bot()
        core = self.a_core()
        self.exchange.on_cancel = self.exchange.fill_some_and_confirm

        self.assertTrue(await core.shutdown())

        self.assert_recorded(core, BOOKED, "0.4", "259.96", fills=1)
        self.assert_in_the_database("ladder", "0.4")

    async def test_the_rows_get_a_fill_of_an_order_of_the_run_before_with_the_next_step(self):
        """If one of them cannot be written the first time. Neither gets it twice then."""
        for method in ("update_or_store_position", "store_or_update_executor"):
            with self.subTest(method):
                await self.leave_an_order_open(method)
                await self.restart_bot(method)
                self.exchange.fill("OID-1", "0.2")
                core = self.a_core()
                recorder, failed = MarketsRecorder.get_instance(), []
                store = getattr(recorder, method)

                def store_the_second_time(row):
                    amount = row.amount if method == "update_or_store_position" else \
                        row.executor_info.custom_info["filled_amount_base"]
                    if amount == Decimal("0.6") and not failed:
                        failed.append(row)
                        raise OSError("the database is locked")
                    return store(row)

                with patch.object(recorder, method, store_the_second_time):
                    self.assertTrue(await core.shutdown())

                self.assertEqual(1, len(failed))
                self.assert_recorded(core, BOOKED, "0.6", "239.92", fills=2, ladder_id=method)
                self.assert_in_the_database(method, "0.6", fee="0.08")

    async def test_an_order_that_stays_open_for_several_runs(self):
        await self.leave_an_order_open()
        for amount, base, quote, trades in (
                ("0.2", "0.6", "239.92", ["T1-OID-1", "T2-OID-1"]),
                ("0.1", "0.7", "229.88", ["T1-OID-1", "T2-OID-1", "T3-OID-1"])):
            await self.restart_bot()
            core = self.a_core()
            self.exchange.on_cancel = self.exchange.ignore
            self.exchange.fill("OID-1", amount)

            self.assertTrue(await core.shutdown())

            booking = self.the_booking(core)
            self.assertEqual(("booked", None), (booking["result"], booking["reason"]))
            fees = Decimal("0.04") * len(trades)
            self.assertEqual(
                [{"connector": "binance", "order_id": "OID-1", "executor_id": "rung of ladder", "trade_ids": trades,
                  "filled_base": Decimal(base), "filled_quote": Decimal(base) * 100,
                  "booked_base": Decimal(base), "booked_quote": Decimal(base) * 100, "booked_fees": fees}],
                self.with_numbers(booking["unresolved_orders"]))
            self.assert_recorded(core, booking, base, quote, fills=len(trades))
            self.assert_in_the_database("ladder", base, fee=fees)

    async def test_an_order_that_the_connector_does_not_know_is_named_at_every_stop(self):
        await self.leave_an_order_open()
        left_open = self.strategy.controller_bookings["ladder"]["unresolved_orders"]
        for _ in range(2):
            await self.start_bot()  # its connector takes nothing over
            core = self.a_core()

            self.assertTrue(await core.shutdown())

            self.assert_recorded(
                core, {**NOTHING_TO_BOOK, "unresolved_orders": left_open}, "0.4", "259.96", fills=1)

    async def test_an_executor_places_no_order_between_the_announcement_and_the_stop(self):
        """Its first turn comes before the one of the task that stops the bot. Without the announcement it places its
        order then."""
        for ladder_id, is_announced, placed in (
                ("announced", True, ["OID-1"]), ("not-announced", False, ["OID-1", "OID-2"])):
            with self.subTest(ladder_id):
                core = await self.start_core(ladder_id)
                self.strategy.executor_orchestrator.execute_action(self.an_action(ladder_id, "too late"))
                stop = asyncio.ensure_future(core.shutdown())
                if is_announced:
                    core.announce_stop(stop)

                self.assertTrue(await stop)

                self.assertEqual(placed, list(self.exchange.placed))
                self.assertEqual({}, self.exchange.tracker.active_orders)
                self.assert_recorded(core, NOTHING_TO_BOOK, "0", "300", fills=0, ladder_id=ladder_id)

    async def test_no_order_is_placed_once_a_stop_was_asked_for(self):
        """The stop begins in a task of its own, and after another one that still runs. Until then an executor that has
        no order yet does not place it, and one whose order has just failed does not place another one."""
        for ladder_id, is_announced in (("announced", True), ("not-announced", False)):
            with self.subTest(ladder_id):
                core = await self.start_core(ladder_id)
                await core._stop_lock.acquire()  # the other stop
                if is_announced:  # the executor has its first turn before the stop has one
                    self.strategy.executor_orchestrator.execute_action(self.an_action(ladder_id, "too late"))
                stop = asyncio.ensure_future(core.shutdown())
                if is_announced:
                    core.announce_stop(stop)
                else:
                    self.strategy.executor_orchestrator.execute_action(self.an_action(ladder_id, "too late"))
                self.exchange.update("OID-1", OrderState.FAILED)

                await self.sleep(0.3)  # an executor looks for something to do every 0.05 seconds

                self.assertEqual(["OID-1"], list(self.exchange.placed))
                core._stop_lock.release()
                self.assertTrue(await stop)
                self.assertEqual(["OID-1"], list(self.exchange.placed))
                self.assert_recorded(core, NOTHING_TO_BOOK, "0", "300", fills=0, ladder_id=ladder_id)

    async def test_a_stop_goes_on_if_the_strategy_cannot_be_told_at_first(self):
        core = await self.start_core()
        self.exchange.on_cancel = self.exchange.fill_some_and_confirm
        begin_stop, errors = self.strategy.begin_stop, [RuntimeError("broken")]

        def begin_the_second_time():
            if errors:
                raise errors.pop()
            begin_stop()

        self.strategy.begin_stop = begin_the_second_time

        self.assertTrue(await core.shutdown())

        self.assertEqual([], errors)
        self.assert_recorded(core, BOOKED, "0.4", "259.96", fills=1)

    async def test_a_booking_that_fails(self):
        """The user is told, but another stop could not repair it."""
        core = await self.start_core()
        self.exchange.on_cancel = self.exchange.fill_some_and_confirm

        with self.full_disk("ladder.json"):
            self.assertTrue(await core.shutdown())

        reason = "the state could not be written (OSError('the disk is full'))"
        self.assert_recorded(
            core, {"result": "failed", "reason": reason, "unresolved_orders": []}, "0", "300", fills=0)
        self.assertEqual(
            [f"Booking the last fills of ladder: {reason}"], core.stop_record.to_dict()["errors"])

    async def test_a_stop_that_is_interrupted(self):
        """The record has the booking at once, because there may be no other stop. If there is one, it adds nothing."""
        core = await self.start_core()
        self.strategy.late_fills_timeout = 60
        stop = asyncio.ensure_future(core.shutdown())
        await self.wait_until(lambda: self.strategy.executor_orchestrator.active_executors == {})
        self.exchange.fill("OID-1", "0.4")
        await self.interrupt(stop)
        self.assertFalse(core.stop_record.stop_complete)
        self.assert_recorded(core, BOOKED, "0.4", "259.96", fills=1)

        self.strategy.late_fills_timeout = 0.2
        self.assertTrue(await core.shutdown())

        self.assert_recorded(core, BOOKED, "0.4", "259.96", fills=1)


class TestThePurseJournal(LadderStopTestCase):
    async def test_a_change_of_the_running_total_changes_the_hash_of_the_file(self):
        """The API stores and compares this hash. The sequence number of the journal does not tell of such a change."""
        ladder = await self.start_bot()
        await self.a_rung()
        self.exchange.fill("OID-1", "0.1")
        await self.a_cycle(ladder)
        content_before, sequence_before = self.files()[1], self.read()[1]["sequence"]
        self.assertEqual(
            [(Decimal("0.1"), Decimal("-10.04"), Decimal("0.04"), 1)], self.running_totals())
        self.exchange.on_cancel = self.exchange.fill_some_and_confirm

        await self.strategy.on_stop()

        self.assertEqual(
            [(Decimal("0.5"), Decimal("-50.08"), Decimal("0.08"), 2)], self.running_totals())
        self.assertEqual(sequence_before, self.read()[1]["sequence"])
        self.assertNotEqual(
            hashlib.sha256(content_before).hexdigest(), hashlib.sha256(self.files()[1]).hexdigest())
