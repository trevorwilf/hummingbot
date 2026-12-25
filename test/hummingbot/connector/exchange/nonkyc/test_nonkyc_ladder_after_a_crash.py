"""HB-10.1: the books of the ladder after a crash.

A run that is killed writes no list of the orders that it leaves open. The connector of the next run takes them over, and
the ladder has to book what they have filled, each fill once. The recorder with its database, the connector, the strategy,
the ladder, the order executor and the trading core are the real ones, with the fake exchange of test_nonkyc_cancelling.
"""
import asyncio
import json
import uuid
from decimal import Decimal
from test.hummingbot.connector.exchange.nonkyc.test_nonkyc_fill_recovery import PAIR
from test.hummingbot.connector.exchange.nonkyc.test_nonkyc_resume import _LadderTestCase
from test.hummingbot.connector.exchange.nonkyc.test_nonkyc_unknown_orders import http_error
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from range_inventory_ladder import RangeInventoryLadderController  # test_nonkyc_resume has added its folder

from hummingbot.connector.exchange.nonkyc import nonkyc_constants as CONSTANTS
from hummingbot.connector.markets_recorder import OrderOrigin
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, TradeUpdate
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
from hummingbot.model.order import Order

HOUR = 3600


class TestTheLadderAfterACrash(_LadderTestCase):

    def setUp(self):
        for name in ("LifecycleWriter", "get_structured_logger"):  # they write into the folder of the logs
            patcher = patch(f"hummingbot.connector.markets_recorder.{name}")
            patcher.start()
            self.addCleanup(patcher.stop)
        super().setUp()

    def create_database(self):
        super().create_database()
        self.sql.engine = SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))  # for the row of a run

    def start_bot(self, config, resumed_from=None, bot_run_id=None):
        super().start_bot(config, resumed_from, bot_run_id=bot_run_id or str(uuid.uuid4()))

    async def kill(self):
        """The process ends in this moment. Nothing is cancelled or booked, and nothing more is written."""
        executors = [executor for executors in self.strategy.executor_orchestrator.active_executors.values()
                     for executor in executors]
        tasks = [runnable.control_loop_task for runnable in (*self.strategy.controllers.values(), *executors)]
        tasks = [task for task in (*tasks, self.strategy.listen_to_executor_actions_task) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def a_cycle(self):
        """What the strategy and the ladders do again and again while the bot runs."""
        self.strategy.update_executors_info()
        for ladder in self.strategy.controllers.values():
            await ladder.update_processed_data()

    def fill(self, order_id, trade_id, quantity, status="Filled", executed="10", exchange_id="EX-1"):
        """The exchange has a new trade of the order, and says this of it from now on."""
        self.exchange.trades.append(self.row(trade_id, order_id=exchange_id, quantity=quantity))
        self.set_order_status(status, executed, client_id=order_id, exchange_id=exchange_id)

    def state(self, ladder_id="ladder"):
        return json.loads((self.directory / f"{ladder_id}.json").read_text(encoding="utf-8"))

    def assert_ledger(self, xmr, usdt, unresolved=(), ladder_id="ladder"):
        """What the ladder owns by its state on the disk, and the orders that it names. The fills in its purse journal add
        up to the same: every ladder here begins with 300 USDT and nothing else."""
        state = self.state(ladder_id)
        self.assertEqual(
            (Decimal(xmr), Decimal(usdt), list(unresolved)),
            (Decimal(state["owned_base"]), Decimal(state["owned_quote"]),
             [order["order_id"] for order in state.get("unresolved_orders") or []]))
        journal = json.loads((self.directory / f"{ladder_id}.purse.json").read_text(encoding="utf-8"))
        totals = [record for record in journal["records"] if record["kind"] == "fills_rollup"]
        self.assertEqual(
            (Decimal(xmr), Decimal(usdt) - 300),
            tuple(sum((Decimal(record[key]) for record in totals), Decimal("0"))
                  for key in ("base_delta_cum", "quote_delta_cum")))

    async def stop_with(self, result, ladder_id="ladder"):
        """The core stops the bot, and the ladder has booked everything that it has to."""
        stop = await self.stop_ladder()
        booking = stop["bookings"][ladder_id]
        self.assertEqual((result, None, []), (booking["result"], booking["reason"], stop["errors"]))
        return booking

    async def assert_that_another_run_changes_nothing(self, config, xmr, usdt, resumed_from=None):
        self.advance(HOUR)
        await self.start_ladder(config, usdt="899.96", xmr="10", resumed_from=resumed_from)
        self.assertEqual({}, self.ex.in_flight_orders)
        await self.status_cycle()
        self.assert_recorded_once([])
        await self.stop_with("nothing_to_book")
        self.assert_ledger(xmr, usdt)

    def assert_took_nothing_over(self):
        for ladder in self.strategy.controllers.values():
            events = [call.args[0] for call in ladder._emit_structured.call_args_list]
            self.assertNotIn("range_ladder_orders_of_a_killed_run", events)

    async def leave_a_partly_filled_order(self):
        """A run that is killed. Of its order, 4 XMR have filled and are booked."""
        await self.start_ladder("first.yml", usdt="1000", xmr="0")
        order_id = await self.place_the_order()
        self.fill(order_id, "t-1", "4", status="Active", executed="4")
        await self.status_cycle()
        await self.a_cycle()
        self.assert_recorded_once(["t-1"])
        self.assert_ledger("4", "259.98")
        await self.kill()
        self.advance(HOUR)
        return order_id

    async def fill_an_order_between_two_runs(self, config, resumed_from=None):
        await self.start_ladder("first.yml", usdt="1000", xmr="0")
        order_id = await self.place_the_order()
        await self.kill()
        self.assert_ledger("0", "300")
        self.advance(HOUR)
        self.fill(order_id, "t-1", "10")

        await self.start_ladder(config, usdt="899.98", xmr="10", resumed_from=resumed_from)
        self.assertEqual([order_id], list(self.ex.in_flight_orders))
        self.assert_ledger("0", "300", [order_id])  # it is named at once, and booked by the stop
        await self.status_cycle()
        await self.a_cycle()
        self.assert_recorded_once(["t-1"])
        self.assert_ledger("0", "300", [order_id])

        booking = await self.stop_with("booked")
        self.assertEqual([], booking["unresolved_orders"])
        self.assert_ledger("10", "199.98")
        await self.assert_that_another_run_changes_nothing(config, "10", "199.98", resumed_from)

    async def test_a_fill_while_no_bot_runs(self):
        await self.fill_an_order_between_two_runs("first.yml")

    async def test_a_new_bot_goes_on_from_the_one_that_was_killed(self):
        await self.fill_an_order_between_two_runs("second.yml", resumed_from="first.yml")

    async def test_only_the_rest_of_an_order_that_was_partly_booked(self):
        order_id = await self.leave_a_partly_filled_order()
        self.fill(order_id, "t-2", "6")

        await self.start_ladder("first.yml", usdt="899.96", xmr="10")
        entry, = self.state()["unresolved_orders"]
        self.assertEqual(["t-1"], entry["trade_ids"])
        self.assertEqual(
            [Decimal("4"), Decimal("40"), Decimal("4"), Decimal("40"), Decimal("0.02")],
            [Decimal(entry[key]) for key in (
                "filled_base", "filled_quote", "booked_base", "booked_quote", "booked_fees")])
        await self.status_cycle()
        self.assert_recorded_once(["t-2"])
        await self.stop_with("booked")

        self.assert_ledger("10", "199.96")
        await self.assert_that_another_run_changes_nothing("first.yml", "10", "199.96")

    async def test_a_fill_that_was_recorded_and_not_booked_yet(self):
        await self.start_ladder("first.yml", usdt="1000", xmr="0")
        order_id = await self.place_the_order()
        self.fill(order_id, "t-1", "4", status="Active", executed="4")
        await self.status_cycle()
        self.assert_recorded_once(["t-1"])
        await self.kill()  # before the next cycle of the ladder
        self.assert_ledger("0", "300")

        self.advance(HOUR)
        self.set_order_status("Cancelled", "4", client_id=order_id)
        await self.start_ladder("first.yml", usdt="959.98", xmr="4")
        await self.status_cycle()
        self.assert_recorded_once([])
        await self.stop_with("booked")

        self.assert_ledger("4", "259.98")
        await self.assert_that_another_run_changes_nothing("first.yml", "4", "259.98")

    async def test_killed_again_while_the_order_is_open(self):
        order_id = await self.leave_a_partly_filled_order()
        await self.start_ladder("first.yml", usdt="959.98", xmr="4")
        await self.a_cycle()
        await self.kill()
        self.assert_ledger("4", "259.98", [order_id])
        self.advance(HOUR)
        self.fill(order_id, "t-2", "6")

        await self.start_ladder("first.yml", usdt="899.96", xmr="10")
        await self.status_cycle()
        self.assert_recorded_once(["t-2"])
        await self.stop_with("booked")

        self.assert_ledger("10", "199.96")
        await self.assert_that_another_run_changes_nothing("first.yml", "10", "199.96")

    async def test_killed_again_after_the_order_has_ended(self):
        """The third run does not get the order any more. Its trades are in the database."""
        order_id = await self.leave_a_partly_filled_order()
        self.fill(order_id, "t-2", "6")
        await self.start_ladder("first.yml", usdt="899.96", xmr="10")
        await self.status_cycle()
        self.assert_recorded_once(["t-2"])
        await self.kill()
        self.assert_ledger("4", "259.98", [order_id])
        self.advance(HOUR)

        await self.start_ladder("first.yml", usdt="899.96", xmr="10")
        self.assertEqual({}, self.ex._order_tracker.all_fillable_orders)
        await self.stop_with("booked")

        self.assert_ledger("10", "199.96")
        await self.assert_that_another_run_changes_nothing("first.yml", "10", "199.96")

    async def test_two_ladders_and_an_order_of_another_strategy(self):
        ladder_ids = ("ladder", "other")
        await self.start_ladder("first.yml", usdt="1000", xmr="0", ladder_ids=ladder_ids)
        first = await self.place_the_order()
        second = await self.place_the_order("other", executor_id="other rung", exchange_id="EX-2")
        await self.create({"id": "EX-3", "createdAt": int(self.now * 1e3)}, client_id="c-3")
        await self.kill()
        self.advance(HOUR)
        self.fill(first, "t-1", "10")
        self.fill(second, "t-2", "4", status="Cancelled", executed="4", exchange_id="EX-2")
        self.fill("c-3", "t-3", "10", exchange_id="EX-3")

        with self.assertLogs(RangeInventoryLadderController.logger(), "WARNING") as logs:
            await self.start_ladder("first.yml", usdt="759.94", xmr="24", ladder_ids=ladder_ids)
        self.assertEqual(sorted((first, second, "c-3")), sorted(self.ex.in_flight_orders))
        self.assertEqual(2, sum("c-3" in line for line in logs.output))  # it could be of either
        self.assert_ledger("0", "300", [first])
        self.assert_ledger("0", "300", [second], ladder_id="other")
        await self.status_cycle()
        self.assert_recorded_once(["t-1", "t-2", "t-3"])
        stop = await self.stop_ladder()

        self.assertEqual({"ladder": "booked", "other": "booked"}, {
            ladder_id: booking["result"] for ladder_id, booking in stop["bookings"].items()})
        self.assertEqual([], stop["errors"])
        self.assert_ledger("10", "199.98")
        self.assert_ledger("4", "259.98", ladder_id="other")

    async def test_a_clean_stop_and_a_start_after_it(self):
        await self.start_ladder("first.yml", usdt="1000", xmr="0")
        order_id = await self.place_the_order()
        self.fill(order_id, "t-1", "4", status="Active", executed="4")
        await self.status_cycle()
        self.exchange.cancel_answers["EX-1"] = http_error(500, path=CONSTANTS.CANCEL_ORDER_PATH_URL)
        booking = (await self.stop_ladder())["bookings"]["ladder"]
        self.assertEqual(("booked", None), (booking["result"], booking["reason"]))
        left_open = booking["unresolved_orders"]
        self.assert_ledger("4", "259.98", [order_id])

        self.advance(HOUR)
        await self.start_ladder("first.yml", usdt="899.98", xmr="4")
        self.assertEqual([order_id], list(self.ex.in_flight_orders))
        self.assertEqual(left_open, self.state()["unresolved_orders"])  # as the stop has written it
        self.assert_took_nothing_over()
        self.set_order_status("Cancelled", "4", client_id=order_id)
        await self.status_cycle()
        await self.stop_with("nothing_to_book")
        self.assert_ledger("4", "259.98")

        await self.assert_that_another_run_changes_nothing("first.yml", "4", "259.98")
        self.assert_took_nothing_over()

    async def test_a_state_of_the_build_before_that_has_forgotten_what_was_booked(self):
        """That build lets go of the progress of the killed run with its first cycle, and names no order. So nobody can
        tell afterwards how much of the order is booked."""
        order_id = await self.leave_a_partly_filled_order()
        with patch.object(RangeInventoryLadderController, "_take_over_orders_of_a_killed_run"):
            await self.start_ladder("first.yml", usdt="959.98", xmr="4")
        await self.kill()
        self.assertEqual({}, self.state()["booked_fill_progress"])
        self.assertNotIn("unresolved_orders", self.state())
        self.advance(HOUR)
        self.fill(order_id, "t-2", "6")

        with self.assertLogs(RangeInventoryLadderController.logger(), "WARNING") as logs:
            await self.start_ladder("first.yml", usdt="899.96", xmr="10")
        self.assertEqual(1, sum(order_id in line and "cannot be told" in line for line in logs.output))
        self.assert_ledger("4", "259.98", [order_id])
        self.assertIsNone(self.state()["unresolved_orders"][0]["trade_ids"])
        await self.status_cycle()
        self.assert_recorded_once(["t-2"])
        stop = await self.stop_ladder()

        booking = stop["bookings"]["ladder"]
        self.assertEqual(("failed", []), (booking["result"], booking["unresolved_orders"]))
        self.assertIn(order_id, booking["reason"])
        self.assert_ledger("4", "259.98")
        await self.assert_that_another_run_changes_nothing("first.yml", "4", "259.98")

    async def test_an_order_whose_row_names_no_controller(self):
        order_id = await self.leave_a_partly_filled_order()
        with self.sql.get_new_session() as session, session.begin():
            session.query(Order).update({"controller_id": None, "executor_id": None})
        self.fill(order_id, "t-2", "6")

        with self.assertLogs(RangeInventoryLadderController.logger(), "WARNING") as logs:
            await self.start_ladder("first.yml", usdt="899.96", xmr="10")
        self.assertEqual(1, sum(order_id in line and "will not be booked" in line for line in logs.output))
        await self.status_cycle()
        self.assert_recorded_once(["t-2"])
        await self.stop_with("nothing_to_book")

        self.assert_ledger("4", "259.98")


class TestWhichTradesTheLedgerHas(TestCase):
    """An order with trades of 2, 3 and 5 XMR at a price of 10, and what was booked of its executor."""

    def trades_in_the_ledger(self, booked, others=(), later=(), is_stored=False, next_run_started=None, entries=()):
        order = InFlightOrder(
            client_order_id="c-1", exchange_order_id="EX-1", trading_pair=PAIR, order_type=OrderType.LIMIT,
            trade_type=TradeType.BUY, amount=Decimal("20"), price=Decimal("10"), creation_timestamp=1)
        for number, amount in enumerate(("2", "3", "5"), start=1):
            order.update_with_trade_update(TradeUpdate(
                trade_id=f"t-{number}", client_order_id="c-1", exchange_order_id="EX-1", trading_pair=PAIR,
                fill_timestamp=number, fill_price=Decimal("10"), fill_base_amount=Decimal(amount),
                fill_quote_amount=Decimal(amount) * 10, fee=AddedToCostTradeFee()))
        ladder = SimpleNamespace(
            _earlier_orders={entry: {"executor_id": entry} for entry in entries}, _d=RangeInventoryLadderController._d,
            _is_state_older_than=lambda run_started: run_started is None)
        origin = OrderOrigin("ladder", "rung", tuple(map(Decimal, others)), set(later), is_stored, next_run_started)
        progress = None if booked is None else {"base": booked[0], "quote": booked[1], "fees": "0"}
        return RangeInventoryLadderController._trades_in_the_ledger(ladder, order, origin, progress)

    def test_the_sum_says_it(self):
        for booked, others, expected in (
                (("0", "0"), (), []),
                (("2", "20"), (), ["t-1"]),
                (("5", "50"), (), ["t-1", "t-2"]),
                (("10", "100"), (), ["t-1", "t-2", "t-3"]),
                (("3", "30"), ("3",), []),  # another order of the executor has all of it
                (("5", "50"), ("3",), ["t-1"]),
                (("5", "50"), ("1", "2"), ["t-1"])):
            with self.subTest(booked=booked, others=others):
                self.assertEqual(expected, self.trades_in_the_ledger(booked, others))

    def test_the_sum_does_not_fit(self):
        for booked, others, later in (
                (("3", "30"), (), ()),
                (("11", "110"), (), ()),
                (("5", "51"), (), ()),
                (("5", "50"), ("6",), ()),
                (("5", "50"), ("4",), ()),
                (("5", "50"), (), ("t-2",))):  # the run that has booked it did not have this trade
            with self.subTest(booked=booked, others=others, later=later):
                self.assertIsNone(self.trades_in_the_ledger(booked, others, later))

    def test_there_is_no_sum(self):
        all_trades = ("t-1", "t-2", "t-3")
        for expected, arguments in (
                ([], {}),
                (None, {"is_stored": True}),  # the ladder drops it when the executor is archived
                ([], {"is_stored": True, "later": all_trades}),
                (None, {"is_stored": True, "later": all_trades, "others": ("1",)}),
                (None, {"next_run_started": 5.0}),  # that run has written the state, so it has dropped it
                (None, {"next_run_started": 5.0, "later": all_trades})):
            with self.subTest(**arguments):
                self.assertEqual(expected, self.trades_in_the_ledger(None, **arguments))

    def test_only_one_order_of_an_executor_is_booked(self):
        self.assertIsNone(self.trades_in_the_ledger(("2", "20"), entries=("rung",)))
        self.assertEqual(["t-1"], self.trades_in_the_ledger(("2", "20"), entries=("other rung",)))
