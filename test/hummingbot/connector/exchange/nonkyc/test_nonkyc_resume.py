"""HB-9.1: a bot goes on from another one, which had another script config.

The environment variable RESUMED_FROM_SCRIPT_CONFIG names the config of the bot before. The recorder with its database and
the connector are the real ones, with the fake exchange of test_nonkyc_cancelling. In the last test the ladder, the
strategy, the order executor and the trading core are real too.
"""
import asyncio
import json
import os
import sys
import tempfile
from decimal import Decimal
from pathlib import Path
from test.hummingbot.connector.exchange.nonkyc.test_nonkyc_cancelling import _CancellingTestCase
from test.hummingbot.connector.exchange.nonkyc.test_nonkyc_fill_recovery import PAIR
from test.hummingbot.connector.exchange.nonkyc.test_nonkyc_unknown_orders import http_error
from test.hummingbot.strategy_v2.executors.order_executor.test_terminal_exposure import a_config
from unittest.mock import MagicMock, patch

from hummingbot.client.config.client_config_map import ClientConfigMap, MarketDataCollectionConfigMap
from hummingbot.connector.exchange.nonkyc import nonkyc_constants as CONSTANTS
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.utils import TradeFillOrderDetails
from hummingbot.core.clock import Clock, ClockMode
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.trading_core import TradingCore
from hummingbot.model.market_state import MarketState
from hummingbot.model.order import Order
from hummingbot.model.trade_fill import TradeFill
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator
from hummingbot.strategy_v2.executors.order_executor.data_types import ExecutionStrategy
from hummingbot.strategy_v2.models.executor_actions import CreateExecutorAction

_CTRL_DIR = Path(__file__).resolve().parents[5] / "controllers" / "market_making"
if str(_CTRL_DIR) not in sys.path:
    sys.path.insert(0, str(_CTRL_DIR))

from range_inventory_ladder import RangeInventoryLadderConfig, RangeInventoryLadderController  # noqa: E402

VARIABLE = "RESUMED_FROM_SCRIPT_CONFIG"


class _ResumeTestCase(_CancellingTestCase):

    def start_over(self):
        super().start_over()
        self.create_database()

    def start_bot(self, config, resumed_from=None, bot_run_id=None):
        """Nothing but the database is left of the bot before. The recorder hands back what it knows, and then the
        connector gets its orders, in the order in which the core does that."""
        self.start_connector()
        with patch.dict(os.environ, {} if resumed_from is None else {VARIABLE: resumed_from}):
            if resumed_from is None:
                os.environ.pop(VARIABLE, None)
            self.recorder = MarketsRecorder(
                sql=self.sql, markets=[self.ex], config_file_path=config, strategy_name="resume",
                market_data_collection=MarketDataCollectionConfigMap(market_data_collection_enabled=False),
                bot_run_id=bot_run_id)
        self.recorder.start()
        self.recorder.restore_market_states(config, self.ex)

    async def create_an_order(self):
        """The first bot buys 10 XMR at a price of 10."""
        await self.create({"id": "EX-1", "createdAt": int(self.now * 1e3)})
        self.set_order_status("Active", "0")

    def saved(self, config):
        """The row with the saved orders of a bot, or None."""
        with self.sql.get_new_session() as session:
            row = session.query(MarketState).filter(MarketState.config_file_path == config).one_or_none()
            return None if row is None else (row.timestamp, row.saved_state)

    def fills(self):
        with self.sql.get_new_session() as session:
            return [(fill.order_id, fill.exchange_trade_id, fill.amount, fill.config_file_path)
                    for fill in session.query(TradeFill).order_by(TradeFill.timestamp)]


class TestTheOrdersOfTheBotBefore(_ResumeTestCase):

    async def test_they_are_taken_over_and_saved_under_the_own_name(self):
        self.start_bot("first.yml")
        await self.create_an_order()
        self.recorder.stop()
        before = self.saved("first.yml")
        self.assertIn("c-1", before[1])

        self.start_bot("second.yml", resumed_from="first.yml")
        self.assertEqual(["c-1"], list(self.ex.in_flight_orders))
        self.assertEqual(before[1], self.saved("second.yml")[1])
        self.recorder.stop()

        self.start_bot("second.yml")  # a restart finds them there, also without the variable
        self.assertEqual(["c-1"], list(self.ex.in_flight_orders))
        self.recorder.stop()
        self.assertEqual(before, self.saved("first.yml"))

    async def test_the_own_state_comes_first(self):
        """An order that has ended since is not brought back from the state of the bot before."""
        self.start_bot("first.yml")
        await self.create_an_order()
        self.recorder.stop()
        before = self.saved("first.yml")
        self.start_bot("second.yml", resumed_from="first.yml")
        self.set_order_status("Cancelled", "0")
        await self.look()
        self.assert_cancelled_once("c-1")
        self.recorder.stop()
        own = self.saved("second.yml")
        # The tracker reports the end before it lets go of the order, so the state still has it, as a cancelled one
        self.assertEqual(
            [str(state.value) for state in (OrderState.OPEN, OrderState.CANCELED)],
            [str(saved_state["c-1"]["last_state"]) for _, saved_state in (before, own)])

        self.start_bot("second.yml", resumed_from="first.yml")

        self.assertEqual({}, self.ex._order_tracker.all_updatable_orders)
        self.assertEqual(own, self.saved("second.yml"))
        self.assertEqual(before, self.saved("first.yml"))

    async def test_nothing_is_taken_over_without_the_variable(self):
        self.start_bot("first.yml")
        await self.create_an_order()
        self.recorder.stop()

        for resumed_from in (None, "", "second.yml"):  # it names no other bot
            with self.subTest(resumed_from=resumed_from):
                self.start_bot("second.yml", resumed_from=resumed_from)
                self.assertEqual({}, self.ex._order_tracker.all_updatable_orders)
                self.assertEqual({}, self.ex._exchange_order_ids)
                self.assertIsNone(self.saved("second.yml"))
                self.recorder.stop()

    async def test_the_log_says_that_nothing_is_saved_under_that_name(self):
        with self.assertLogs(MarketsRecorder.logger(), "WARNING") as logs:
            self.start_bot("second.yml", resumed_from="first.yml")
        self.assertEqual(1, sum("nothing is saved under that name for nonkyc" in line for line in logs.output))
        self.assertIsNone(self.saved("second.yml"))

    async def test_a_late_fill_of_an_order_that_has_ended(self):
        """It was cancelled before the bot stopped, and the state was saved again after that. So no saved state has it,
        and only its row and that of its trade say whose it was. The exchange lists one more trade."""
        self.start_bot("first.yml")
        await self.create_an_order()
        self.exchange.trades.append(self.row("t-1", quantity="4"))
        self.set_order_status("Cancelled", "4")
        await self.look()
        self.assert_cancelled_once("c-1")
        with self.sql.get_new_session() as session, session.begin():  # as with the next event of any order
            self.recorder.save_market_states("first.yml", self.ex, session=session)
        self.assertNotIn("c-1", self.saved("first.yml")[1])
        self.recorder.stop()
        self.advance(60)
        self.exchange.trades.append(self.row("t-2", quantity="1"))

        self.start_bot("second.yml", resumed_from="first.yml")
        self.assertNotIn("c-1", self.saved("second.yml")[1])
        self.assertEqual({"EX-1": "c-1"}, self.ex._exchange_order_ids)
        self.assertIn(TradeFillOrderDetails("nonkyc", "t-1", PAIR), self.ex._current_trade_fills)
        await self.look(after=120, times=2)

        self.assert_recorded_once(["t-2"])
        self.assertEqual(
            [("c-1", "t-1", Decimal("4"), "first.yml"), ("c-1", "t-2", Decimal("1"), "second.yml")], self.fills())

    async def test_an_order_that_was_taken_over_twice(self):
        """Its row has the name of the first bot, which the third one does not know. It is in the saved state."""
        self.start_bot("first.yml")
        await self.create_an_order()
        self.exchange.trades.append(self.row("t-1", quantity="4"))
        self.set_order_status("Active", "4")
        await self.look()
        self.recorder.stop()
        self.start_bot("second.yml", resumed_from="first.yml")
        self.recorder.stop()

        self.start_bot("third.yml", resumed_from="second.yml")
        self.assertEqual(["c-1"], list(self.ex.in_flight_orders))
        self.assertEqual({"EX-1": "c-1"}, self.ex._exchange_order_ids)
        self.assertIn(TradeFillOrderDetails("nonkyc", "t-1", PAIR), self.ex._current_trade_fills)
        self.set_order_status("Cancelled", "4")
        await self.look(after=120)
        self.assert_cancelled_once("c-1")
        self.ex._order_tracker._cached_orders.clear()  # only the recorder has told the connector about it now
        self.exchange.trades.append(self.row("t-2", quantity="1"))
        await self.look(after=120, times=2)

        self.assert_recorded_once(["t-2"])
        self.assertEqual(
            [("c-1", "t-1", Decimal("4"), "first.yml"), ("c-1", "t-2", Decimal("1"), "third.yml")], self.fills())


class _LadderTestCase(_ResumeTestCase):
    """An order of the ladder is for 10 XMR at a price of 10. Every trade costs a fee of 0.02 USDT."""

    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.state_path = self.directory / "ladder.json"

        self.sleep = real_sleep = asyncio.sleep

        async def short_sleep(delay, result=None):
            return await real_sleep(delay / 20, result)

        for patcher in (patch("hummingbot.core.trading_core.RateOracle"),
                        patch("hummingbot.core.connector_manager.RateOracle"),
                        patch("asyncio.sleep", short_sleep)):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def start_ladder(self, config, usdt, xmr, resumed_from=None, ladder_ids=("ladder",)):
        """The startup gate of the strategy stays closed, so the ladder places no orders of its own."""
        self.start_bot(config, resumed_from)
        for asset, amount in (("USDT", usdt), ("XMR", xmr)):
            self.ex._account_balances[asset] = self.ex._account_available_balances[asset] = Decimal(amount)
        self.ex.get_price_by_type = lambda trading_pair, price_type: Decimal("10.5")
        self.ex.order_book_tracker._order_books_initialized.set()
        self.assertTrue(self.ex.ready)

        self.strategy = StrategyV2Base({"nonkyc": self.ex})
        self.strategy.markets = {"nonkyc": {PAIR}}
        self.strategy.late_fills_timeout = 0.2
        self.strategy.max_executors_close_attempts = 2
        self.strategy._set_current_timestamp(self.now)
        self.strategy.order_tracker._set_current_timestamp(self.now)
        for ladder_id in ladder_ids:
            self.strategy.controllers[ladder_id] = self.a_ladder(ladder_id)
        self.strategy.executor_orchestrator = ExecutorOrchestrator(self.strategy)
        self.strategy.start(None, self.now)
        for ladder in self.strategy.controllers.values():
            await ladder.update_processed_data()  # it reads its files, or makes them

    def a_ladder(self, ladder_id) -> RangeInventoryLadderController:
        ladder = RangeInventoryLadderController(
            RangeInventoryLadderConfig(
                id=ladder_id,
                controller_name="range_inventory_ladder",
                controller_type="market_making",
                connector_name="nonkyc",
                trading_pair=PAIR,
                total_amount_quote=Decimal("300"),
                max_fund_value_quote=Decimal("1000"),
                buy_prices=[Decimal("10"), Decimal("9.5")],
                buy_amounts_pct=[Decimal("1"), Decimal("1")],
                sell_prices=[Decimal("11"), Decimal("11.5")],
                sell_amounts_pct=[Decimal("1"), Decimal("1")],
                min_order_quote=Decimal("5"),
                fee_rate=Decimal("0.01"),
                allow_absolute_state_file_name=True,
                state_file_name=str(self.directory / f"{ladder_id}.json"),
            ),
            self.strategy.market_data_provider,
            self.strategy.actions_queue,
        )
        ladder._emit_structured = MagicMock()  # it would write into the data folder
        return ladder

    async def wait_until(self, condition):
        async def poll():
            while not condition():
                await self.sleep(0.01)

        await asyncio.wait_for(poll(), 5)

    def start_an_executor(self, ladder_id="ladder", executor_id="rung", **changes):
        """An order executor of the ladder. It places its order in its control loop."""
        config = dict(
            id=executor_id, connector_name="nonkyc", trading_pair=PAIR, amount=Decimal("10"), price=Decimal("10"),
            execution_strategy=ExecutionStrategy.LIMIT, level_id="buy_0")
        orchestrator = self.strategy.executor_orchestrator
        orchestrator.execute_action(CreateExecutorAction(
            controller_id=ladder_id, executor_config=a_config(**{**config, **changes})))
        return orchestrator.active_executors[ladder_id][-1]

    async def place_the_order(self, ladder_id="ladder", executor_id="rung", exchange_id="EX-1", **changes):
        """An order executor of the ladder places it. Returns the id that the bot has given it."""
        self.exchange.creation_answers.append({"id": exchange_id, "createdAt": int(self.now * 1e3)})
        executor = self.start_an_executor(ladder_id, executor_id, **changes)
        await self.wait_until(lambda: executor._order is not None and executor._order.is_open)
        return executor._order.order_id

    async def stop_ladder(self):
        """The core stops the bot. Returns the record of the stop."""
        with patch("hummingbot.core.gateway.gateway_http_client.GatewayHttpClient.start_monitor"):
            core = TradingCore(ClientConfigMap(), Path("no_scripts"))
        core._gateway_monitor = None
        core.CANCEL_CONFIRMATION_TIMEOUT = core.LATE_FILLS_TIMEOUT = 0.1
        core.CONNECTOR_STOP_TIMEOUT = 5
        core.connector_manager.connectors["nonkyc"] = self.ex
        core.markets_recorder = self.recorder
        core.clock = Clock(ClockMode.REALTIME)
        core.clock.add_iterator(self.ex)
        core.clock.add_iterator(self.strategy)
        core.clock.__enter__()
        core.strategy = self.strategy
        core._strategy_running = True

        is_complete = await asyncio.wait_for(core.shutdown(), 30)

        self.assertTrue(is_complete, core.stop_record.error_texts)
        return core.stop_record.to_dict()

    def assert_owned(self, xmr, usdt, unresolved_orders):
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual((Decimal(xmr), Decimal(usdt)), (Decimal(state["owned_base"]), Decimal(state["owned_quote"])))
        self.assertEqual(unresolved_orders, state["unresolved_orders"])


class TestAnOrderOfTheLadder(_LadderTestCase):

    async def test_it_fills_while_no_bot_runs_and_is_booked_once(self):
        await self.start_ladder("first.yml", usdt="1000", xmr="0")
        order_id = await self.place_the_order()
        self.exchange.trades.append(self.row("t-1", quantity="4"))
        self.set_order_status("Active", "4", client_id=order_id)
        await self.status_cycle()
        self.exchange.cancel_answers["EX-1"] = http_error(500, path=CONSTANTS.CANCEL_ORDER_PATH_URL)

        stop = await self.stop_ladder()

        left_open = stop["bookings"]["ladder"]["unresolved_orders"]
        self.assertEqual([(order_id, Decimal("4"))],
                         [(order["order_id"], Decimal(order["filled_base"])) for order in left_open])
        self.assertEqual([{"connector": "nonkyc", "order_id": order_id}], stop["in_flight_orders"])
        self.assert_owned("4", "259.98", left_open)
        saved_by_the_first = self.saved("first.yml")

        # Nobody follows the order now
        self.advance(3600)
        self.exchange.trades.append(self.row("t-2", quantity="6"))
        self.set_order_status("Filled", "10", client_id=order_id)

        await self.start_ladder("second.yml", usdt="899.96", xmr="10", resumed_from="first.yml")
        self.assertEqual([order_id], list(self.ex.in_flight_orders))
        await self.status_cycle()
        self.assert_recorded_once(["t-2"])

        stop = await self.stop_ladder()

        booking = stop["bookings"]["ladder"]
        self.assertEqual(("booked", None, []), (booking["result"], booking["reason"], booking["unresolved_orders"]))
        self.assertEqual(([], []), (stop["in_flight_orders"], stop["errors"]))
        self.assert_owned("10", "199.96", [])

        # A restart, which looks at the same trades again, changes nothing
        self.advance(3600)
        await self.start_ladder("second.yml", usdt="899.96", xmr="10", resumed_from="first.yml")
        self.assertEqual({}, self.ex.in_flight_orders)
        await self.status_cycle()
        self.assert_recorded_once([])
        stop = await self.stop_ladder()
        self.assertEqual("nothing_to_book", stop["bookings"]["ladder"]["result"])
        self.assert_owned("10", "199.96", [])

        self.assertEqual(
            [(order_id, "t-1", Decimal("4"), "first.yml"), (order_id, "t-2", Decimal("6"), "second.yml")],
            self.fills())
        with self.sql.get_new_session() as session:
            order = session.query(Order).one()
            self.assertEqual(
                (order_id, "EX-1", "first.yml", "BuyOrderCompleted"),
                (order.id, order.exchange_order_id, order.config_file_path, order.last_status))
        self.assertEqual(saved_by_the_first, self.saved("first.yml"))
