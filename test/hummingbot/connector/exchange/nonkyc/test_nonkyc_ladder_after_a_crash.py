"""HB-10.1: the books of the ladder after a crash.

A run that is killed leaves a run id. The next ladder waits, books new fills of restored orders and leaves the
owner to assess earlier trades. The recorder with its database, the connector, the strategy, the ladder, the order
executor and the trading core are the real ones, with the fake exchange of test_nonkyc_cancelling.
"""
import asyncio
import json
import uuid
from decimal import Decimal
from test.hummingbot.connector.exchange.nonkyc.test_nonkyc_resume import _LadderTestCase
from test.hummingbot.connector.exchange.nonkyc.test_nonkyc_unknown_orders import http_error
from types import SimpleNamespace
from unittest.mock import patch

from range_inventory_ladder import RangeInventoryLadderController  # test_nonkyc_resume has added its folder

from hummingbot.connector.exchange.nonkyc import nonkyc_constants as CONSTANTS
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.trade_fee import TradeFeeBase
from hummingbot.model.order import Order
from hummingbot.model.trade_fill import TradeFill

HOUR = 3600


class TestTheLadderAfterACrash(_LadderTestCase):

    def setUp(self):
        self.run_ids = []
        for name in ("LifecycleWriter", "get_structured_logger"):  # they write into the folder of the logs
            patcher = patch(f"hummingbot.connector.markets_recorder.{name}")
            patcher.start()
            self.addCleanup(patcher.stop)
        super().setUp()

    def create_database(self):
        super().create_database()
        self.sql.engine = SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))  # for the row of a run

    def start_bot(self, config, resumed_from=None, bot_run_id=None):
        self.run_ids.append(bot_run_id or str(uuid.uuid4()))
        super().start_bot(config, resumed_from, bot_run_id=self.run_ids[-1])

    async def kill(self):
        """The process ends in this moment. Nothing is cancelled or booked, and nothing more is written."""
        executors = [executor for executors in self.strategy.executor_orchestrator.active_executors.values()
                     for executor in executors]
        tasks = [runnable.control_loop_task for runnable in (*self.strategy.controllers.values(), *executors)]
        tasks = [task for task in (*tasks, self.strategy.listen_to_executor_actions_task) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def a_cycle(self, *, legacy_report=False):
        """What the strategy and the ladders do again and again while the bot runs."""
        self.strategy.update_executors_info()
        for ladder in self.strategy.controllers.values():
            if legacy_report:
                # Reproduce the pre-R10 run that wrote the ambiguous ledger.
                # Without native totals it sampled the live replacement alone.
                for executor in ladder.executors_info:
                    executor.custom_info.pop("native_fees")
            await ladder.update_processed_data()

    def fill(self, order_id, trade_id, quantity, status="Filled", executed="10", exchange_id="EX-1", amount="10",
             **changes):
        """The exchange has a new trade of the order, and says this of it from now on. `changes` are those of the row of
        the trade."""
        self.exchange.trades.append(self.row(trade_id, order_id=exchange_id, quantity=quantity, **changes))
        self.set_order_status(status, executed, client_id=order_id, exchange_id=exchange_id, amount=amount)

    def state(self, ladder_id="ladder"):
        return json.loads((self.directory / f"{ladder_id}.json").read_text(encoding="utf-8"))

    def recorded_trades(self):
        """The rows of the trades, each with the number of the run that has written it."""
        with self.sql.get_new_session() as session:
            exchange_ids = {order.id: order.exchange_order_id for order in session.query(Order)}
            return sorted(
                (self.run_ids.index(fill.bot_run_id), fill.exchange_trade_id, exchange_ids[fill.order_id],
                 fill.trade_type, fill.amount, fill.price, fill.trade_fee_in_quote,
                 round(fill.exchange_timestamp_ms / 1e3))
                for fill in session.query(TradeFill))

    def assert_in_the_database(self, *trades_of_runs, fee="0.02"):
        """Every trade has one row, written by the run that has found it, with what the exchange says of the trade. The
        arguments are the trades of the first run, of the second one and so on."""
        rows = {row["id"]: row for row in self.exchange.trades}
        self.assertEqual(
            [(run, trade_id, rows[trade_id]["orderid"], rows[trade_id]["side"].upper(),
              Decimal(rows[trade_id]["quantity"]), Decimal(rows[trade_id]["price"]),
              None if fee is None else Decimal(fee), round(rows[trade_id]["timestamp"] / 1e3))
             for run, trade_ids in enumerate(trades_of_runs) for trade_id in trade_ids],
            self.recorded_trades())

    def set_recorded_fee(self, trade_id, fee):
        """Changes the fee in the row of a trade. Returns the one that it had."""
        with self.sql.get_new_session() as session, session.begin():
            trade = session.query(TradeFill).filter(TradeFill.exchange_trade_id == trade_id).one()
            before, trade.trade_fee = trade.trade_fee, fee
        return before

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
        recorded_trades = self.recorded_trades()
        self.advance(HOUR)
        await self.start_ladder(config, usdt="899.96", xmr="10", resumed_from=resumed_from)
        self.assertEqual({}, self.ex.in_flight_orders)
        await self.status_cycle()
        self.assert_recorded_once([])
        await self.stop_with("nothing_to_book")
        self.assert_ledger(xmr, usdt)
        self.assertEqual(recorded_trades, self.recorded_trades())

    def assert_waiting(self, ladder_id="ladder"):
        ladder = self.strategy.controllers[ladder_id]
        marker = self.state(ladder_id)["run"]
        self.assertIn(f"go_on {marker['id']}", ladder.to_format_status()[0])
        self.assertEqual([], ladder.create_actions_proposal())

    def assert_took_nothing_over(self):
        for ladder in self.strategy.controllers.values():
            self.assertNotIn("after_crash", ladder.get_custom_info())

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
        self.assert_ledger("0", "300", [order_id])
        self.assert_waiting()
        await self.status_cycle()
        await self.a_cycle()
        self.assert_recorded_once(["t-1"])
        self.assert_ledger("10", "199.98", [order_id])
        self.assert_waiting()

        booking = await self.stop_with("nothing_to_book")
        self.assertEqual([], booking["unresolved_orders"])
        self.assert_ledger("10", "199.98")
        self.assert_in_the_database([], ["t-1"])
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
        self.assert_waiting()
        await self.status_cycle()
        self.assert_recorded_once(["t-2"])
        await self.stop_with("booked")

        self.assert_ledger("10", "199.96")
        self.assert_in_the_database(["t-1"], ["t-2"])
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
        self.assert_waiting()
        await self.stop_with("nothing_to_book")

        self.assert_ledger("0", "300")
        self.assert_in_the_database(["t-1"])
        await self.assert_that_another_run_changes_nothing("first.yml", "0", "300")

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
        self.assert_in_the_database(["t-1"], [], ["t-2"])
        await self.assert_that_another_run_changes_nothing("first.yml", "10", "199.96")

    async def test_killed_again_after_the_order_has_ended(self):
        """The third run has only recorder evidence for the second fill."""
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
        self.assert_waiting()
        marker = self.state()["run"]
        await self.stop_with("nothing_to_book")

        self.assertEqual(marker, self.state()["run"])
        self.assert_ledger("4", "259.98")
        self.assert_in_the_database(["t-1"], ["t-2"])
        await self.assert_that_another_run_changes_nothing("first.yml", "4", "259.98")

    async def test_the_trades_of_an_order_that_has_ended_cannot_be_read(self):
        """Neither a bad fee record nor its repair can change the durable booking."""
        order_id = await self.leave_a_partly_filled_order()
        self.fill(order_id, "t-2", "6")
        await self.start_ladder("first.yml", usdt="899.96", xmr="10")
        await self.status_cycle()
        await self.kill()
        fee = self.set_recorded_fee("t-2", {})
        self.advance(HOUR)

        marker = self.state()["run"]
        with self.assertLogs(RangeInventoryLadderController.logger(), "ERROR") as logs:
            await self.start_ladder("first.yml", usdt="899.96", xmr="10")
            self.assert_waiting()
            await self.stop_with("nothing_to_book")
        self.assertEqual(1, sum(marker["id"] in line and "may be incomplete" in line for line in logs.output))
        self.assertEqual(marker, self.state()["run"])
        self.assert_ledger("4", "259.98")

        self.set_recorded_fee("t-2", fee)
        self.advance(HOUR)
        await self.start_ladder("first.yml", usdt="899.96", xmr="10")
        self.assert_waiting()
        await self.stop_with("nothing_to_book")
        self.assertEqual(marker, self.state()["run"])
        self.assert_ledger("4", "259.98")
        self.assert_in_the_database(["t-1"], ["t-2"])
        await self.assert_that_another_run_changes_nothing("first.yml", "4", "259.98")

    async def leave_an_order_without_an_answer(self):
        """A run that is killed before the exchange has answered the creation of its order. The database has no row of
        the order, only the saved state of the connector has it. It fills after that."""
        await self.start_ladder("first.yml", usdt="1000", xmr="0")
        answer = asyncio.get_running_loop().create_future()
        self.exchange.creation_answers.append(answer)
        self.start_an_executor()
        await self.wait_until(lambda: self.exchange.creations)
        await self.kill()
        answer.cancel()
        await self.let_the_tracker_finish()
        with self.sql.get_new_session() as session:
            self.assertEqual(0, session.query(Order).count())
        self.advance(HOUR)
        order_id = self.exchange.creations[0]["userProvidedId"]
        self.fill(order_id, "t-1", "10")
        return order_id

    async def test_an_order_whose_creation_was_not_answered(self):
        order_id = await self.leave_an_order_without_an_answer()

        await self.start_ladder("first.yml", usdt="899.98", xmr="10")
        self.assertEqual([order_id], list(self.ex.in_flight_orders))
        self.assertEqual([[]], [entry["trade_ids"] for entry in self.state()["unresolved_orders"]])
        await self.status_cycle()
        self.assert_recorded_once(["t-1"])
        self.assert_ledger("0", "300", [order_id])
        await self.stop_with("booked")

        self.assert_ledger("10", "199.98")
        self.assert_in_the_database([], ["t-1"])
        await self.assert_that_another_run_changes_nothing("first.yml", "10", "199.98")

    async def test_killed_twice_after_a_creation_that_was_not_answered(self):
        """Once before the exchange has named the order, and once after its trade was recorded."""
        order_id = await self.leave_an_order_without_an_answer()
        # The restored order is cancelled on startup. Hold that request across
        # the kill so its status lookup cannot record the trade in this run.
        answer = asyncio.get_running_loop().create_future()
        self.exchange.on_cancel = lambda _: answer
        await self.start_ladder("first.yml", usdt="899.98", xmr="10")
        await self.wait_until(lambda: self.exchange.cancels)
        self.assertEqual([order_id], self.exchange.cancels)
        await self.kill()
        answer.cancel()
        self.exchange.on_cancel = None
        await self.let_the_tracker_finish()
        self.assert_in_the_database([])
        self.assert_ledger("0", "300", [order_id])
        self.advance(HOUR)
        await self.start_ladder("first.yml", usdt="899.98", xmr="10")
        await self.status_cycle()
        self.assert_recorded_once(["t-1"])
        await self.kill()
        self.assert_ledger("0", "300", [order_id])
        self.advance(HOUR)

        await self.start_ladder("first.yml", usdt="899.98", xmr="10")
        self.assertEqual({}, self.ex._order_tracker.all_fillable_orders)
        self.assert_waiting()
        await self.stop_with("nothing_to_book")

        self.assert_ledger("0", "300")
        self.assert_in_the_database([], [], ["t-1"])
        await self.assert_that_another_run_changes_nothing("first.yml", "0", "300")

    async def replace_the_order(self, order_id, executed):
        """The exchange cancels the order, and its executor places another one for the rest. Returns the id of that."""
        executor, = self.strategy.executor_orchestrator.active_executors["ladder"]
        self.exchange.creation_answers.append({"id": "EX-2", "createdAt": int(self.now * 1e3)})
        self.set_order_status("Cancelled", executed, client_id=order_id)
        await self.status_cycle()
        await self.wait_until(lambda: executor._order is not None and executor._order.order_id != order_id
                              and executor._order.is_open)
        return executor._order.order_id

    async def test_native_report_books_both_orders_before_the_kill(self):
        await self.start_ladder("first.yml", usdt="1000", xmr="0")
        first = await self.place_the_order()
        self.fill(first, "t-1", "4", status="Active", executed="4")
        await self.status_cycle()
        await self.a_cycle()
        self.assert_ledger("4", "259.98")
        second = await self.replace_the_order(first, "4")
        self.fill(second, "t-2", "4", status="Active", executed="4", exchange_id="EX-2", amount="6")
        await self.status_cycle()
        for _ in range(2):
            await self.a_cycle()
            self.assert_ledger("8", "219.96")
        await self.kill()
        self.advance(HOUR)
        self.set_order_status("Cancelled", "4", client_id=second, exchange_id="EX-2", amount="6")
        await self.start_ladder("first.yml", usdt="919.96", xmr="8")
        self.assert_waiting()
        self.assert_ledger("8", "219.96", [second])
        await self.status_cycle()
        await self.stop_with("nothing_to_book")
        self.assert_ledger("8", "219.96")
        self.assert_in_the_database(["t-1", "t-2"])

    async def test_no_reconstruction_even_when_the_old_sums_fit(self):
        """A second order's old fills are for review, even when the progress appears to match."""
        await self.start_ladder("first.yml", usdt="1000", xmr="0")
        first = await self.place_the_order()
        self.fill(first, "t-1", "4", status="Active", executed="4")
        await self.status_cycle()
        await self.a_cycle()
        second = await self.replace_the_order(first, "4")
        self.fill(second, "t-2", "4", status="Active", executed="4", exchange_id="EX-2", amount="6")
        await self.status_cycle()
        await self.a_cycle(legacy_report=True)
        self.assert_ledger("4", "259.98")
        await self.kill()
        self.advance(HOUR)
        self.set_order_status("Cancelled", "4", client_id=second, exchange_id="EX-2", amount="6")

        await self.start_ladder("first.yml", usdt="919.96", xmr="8")
        self.assert_waiting()
        self.assertEqual([["t-2"]], [entry["trade_ids"] for entry in self.state()["unresolved_orders"]])
        self.assert_ledger("4", "259.98", [second])
        await self.status_cycle()
        await self.stop_with("nothing_to_book")

        self.assert_ledger("4", "259.98")
        self.assert_in_the_database(["t-1", "t-2"])
        await self.assert_that_another_run_changes_nothing("first.yml", "4", "259.98")

    async def test_two_orders_of_an_executor_whose_trades_do_not_add_up(self):
        """The ledger has 2 XMR for 20 USDT, which are the two trades of the second order. The trade of the first one
        and one of the second make 2 XMR too, but for 19 USDT. So no trade is taken for the one that is not booked."""
        await self.start_ladder("first.yml", usdt="1000", xmr="0")
        first = await self.place_the_order()
        self.fill(first, "t-1", "1", status="Active", executed="1", price="9")
        await self.status_cycle()
        await self.a_cycle()
        self.assert_ledger("1", "290.98")
        second = await self.replace_the_order(first, "1")
        for trade_id, executed in (("t-2", "1"), ("t-3", "2")):
            self.fill(second, trade_id, "1", status="Active", executed=executed, exchange_id="EX-2", amount="9")
            await self.status_cycle()
            await self.a_cycle(legacy_report=True)
        self.assert_ledger("2", "279.96")
        await self.kill()
        self.advance(HOUR)
        self.set_order_status("Cancelled", "2", client_id=second, exchange_id="EX-2", amount="9")

        await self.start_ladder("first.yml", usdt="970.94", xmr="3")
        entry, = self.state()["unresolved_orders"]
        self.assert_waiting()
        self.assertEqual((second, ["t-2", "t-3"]), (entry["order_id"], entry["trade_ids"]))
        await self.status_cycle()
        await self.stop_with("nothing_to_book")

        self.assert_ledger("2", "279.96")
        self.assert_in_the_database(["t-1", "t-2", "t-3"])
        await self.assert_that_another_run_changes_nothing("first.yml", "2", "279.96")

    async def test_an_order_was_replaced_before_the_ladder_had_all_of_it(self):
        """The second order never fills. The ladder reports the interrupted run and leaves the books alone."""
        await self.start_ladder("first.yml", usdt="1000", xmr="0")
        first = await self.place_the_order()
        self.fill(first, "t-1", "1", status="Active", executed="1")
        await self.status_cycle()
        await self.a_cycle()
        self.fill(first, "t-2", "1", status="Active", executed="2")
        await self.status_cycle()
        second = await self.replace_the_order(first, "2")
        self.assert_ledger("1", "289.98")
        await self.kill()
        self.advance(HOUR)
        self.set_order_status("Cancelled", "0", client_id=second, exchange_id="EX-2", amount="8")

        await self.start_ladder("first.yml", usdt="979.96", xmr="2")
        entry, = self.state()["unresolved_orders"]
        self.assert_waiting()
        self.assertEqual((second, []), (entry["order_id"], entry["trade_ids"]))
        await self.status_cycle()
        booking = await self.stop_with("nothing_to_book")

        self.assertEqual([], booking["unresolved_orders"])
        self.assert_ledger("1", "289.98")
        self.assert_in_the_database(["t-1", "t-2"])
        await self.assert_that_another_run_changes_nothing("first.yml", "1", "289.98")

    async def test_an_order_was_replaced_before_the_ladder_had_anything_of_it(self):
        """Only the trade seen after takeover is new. The earlier trade stays in the recorder."""
        await self.start_ladder("first.yml", usdt="1000", xmr="0")
        first = await self.place_the_order()
        self.fill(first, "t-1", "1", status="Active", executed="1")
        await self.status_cycle()
        second = await self.replace_the_order(first, "1")
        await self.kill()
        self.assert_ledger("0", "300")
        self.advance(HOUR)
        self.fill(second, "t-2", "9", executed="9", exchange_id="EX-2", amount="9")

        await self.start_ladder("first.yml", usdt="899.96", xmr="10")
        entry, = self.state()["unresolved_orders"]
        self.assert_waiting()
        self.assertEqual((second, []), (entry["order_id"], entry["trade_ids"]))
        await self.status_cycle()
        self.assert_recorded_once(["t-2"])
        booking = (await self.stop_ladder())["bookings"]["ladder"]

        self.assertEqual(("booked", [], None),
                         (booking["result"], booking["unresolved_orders"], booking["reason"]))
        self.assert_ledger("9", "209.98")
        self.assert_in_the_database(["t-1"], ["t-2"])
        await self.assert_that_another_run_changes_nothing("first.yml", "9", "209.98")

    async def book_a_fee_in_another_asset(self, usdt, **rate_at_the_fill):
        """The earlier trade stays in the recorder whatever rate is available after the kill."""
        await self.start_ladder("first.yml", usdt="1000", xmr="0")
        order_id = await self.place_the_order()
        self.fill(order_id, "t-1", "4", status="Active", executed="4", alternateFeeAsset="SOL", alternateFee="0.01")
        with patch.object(TradeFeeBase, "_get_exchange_rate", **rate_at_the_fill):
            await self.status_cycle()
        self.assert_recorded_once(["t-1"])
        await self.kill()
        self.advance(HOUR)
        self.set_order_status("Cancelled", "4", client_id=order_id)

        with patch.object(TradeFeeBase, "_get_exchange_rate", return_value=Decimal("5")):
            await self.start_ladder("first.yml", usdt="960", xmr="4")
            await self.status_cycle()
            self.assert_waiting()
            booking = await self.stop_with("nothing_to_book")
        self.assert_ledger("0", usdt)
        return booking

    async def test_a_fee_in_another_asset_costs_what_it_did_at_the_fill(self):
        booking = await self.book_a_fee_in_another_asset("300", return_value=Decimal("2"))
        self.assertNotIn("unavailable_fees", booking)
        self.assert_in_the_database(["t-1"], fee="0.02")

    async def test_a_fee_in_another_asset_that_had_no_rate_at_the_fill(self):
        """An old record without a rate is no reason to estimate a debit after a kill."""
        booking = await self.book_a_fee_in_another_asset("300", side_effect=ValueError("no rate"))
        self.assertNotIn("unavailable_fees", booking)
        self.assertNotIn("unavailable_fees", self.state())
        self.assert_in_the_database(["t-1"], fee=None)

    async def fill_orders_of_both_sides(self, is_killed_again):
        """One ladder that owns 10 XMR leaves three orders. One buys 4 XMR at 10 and is half filled and open. The others
        sell 4 XMR at 11 and 5 XMR at 11.5, and have filled."""
        await self.start_ladder("first.yml", usdt="1000", xmr="0")
        self.fill(await self.place_the_order(), "t-1", "10")
        await self.status_cycle()
        await self.a_cycle()
        self.assert_ledger("10", "199.98")
        for asset, amount in (("USDT", "899.98"), ("XMR", "10")):
            self.ex._account_balances[asset] = self.ex._account_available_balances[asset] = Decimal(amount)
        order_ids = [
            await self.place_the_order(
                executor_id=level_id, exchange_id=exchange_id, side=side, amount=Decimal(amount), price=Decimal(price),
                level_id=level_id)
            for level_id, exchange_id, side, amount, price in (
                ("buy_1", "EX-2", TradeType.BUY, "4", "10"),
                ("sell_0", "EX-3", TradeType.SELL, "4", "11"),
                ("sell_1", "EX-4", TradeType.SELL, "5", "11.5"))]
        await self.kill()
        self.advance(HOUR)
        purchase, first_sale, second_sale = order_ids
        self.fill(purchase, "t-2", "2", status="Active", executed="2", exchange_id="EX-2", amount="4")
        self.fill(first_sale, "t-3", "4", executed="4", exchange_id="EX-3", amount="4", side="Sell", price="11")
        self.fill(second_sale, "t-4", "5", executed="5", exchange_id="EX-4", amount="5", side="Sell", price="11.5")

        await self.start_ladder("first.yml", usdt="981.42", xmr="3")
        self.assertEqual([[], [], []], [entry["trade_ids"] for entry in self.state()["unresolved_orders"]])
        await self.let_the_tracker_finish()
        self.assertCountEqual(["EX-2", "EX-3", "EX-4"], self.exchange.cancels)
        await self.status_cycle()
        self.assert_recorded_once(["t-2", "t-3", "t-4"])
        self.assert_ledger("10", "199.98", order_ids)
        if is_killed_again:
            await self.kill()
            self.advance(HOUR)
            await self.start_ladder("first.yml", usdt="981.42", xmr="3")
            self.assertEqual([purchase], list(self.ex._order_tracker.all_fillable_orders))
            self.assert_waiting()
            # The tracker still has the purchase. Only the recorder has the sales.
            self.assert_ledger("12", "179.96", order_ids)
        self.exchange.on_cancel = lambda _: self.set_order_status(
            "Cancelled", "2", client_id=purchase, exchange_id="EX-2", amount="4")
        await self.let_the_tracker_finish()
        await self.stop_with("nothing_to_book" if is_killed_again else "booked")

        self.assertEqual(["EX-2"], self.exchange.cancels[3:])
        expected = ("12", "179.96") if is_killed_again else ("3", "281.42")
        self.assert_ledger(*expected)
        self.assert_in_the_database(["t-1"], ["t-2", "t-3", "t-4"])
        await self.assert_that_another_run_changes_nothing("first.yml", *expected)

    async def test_orders_of_both_sides(self):
        await self.fill_orders_of_both_sides(is_killed_again=False)

    async def test_orders_of_both_sides_and_killed_again(self):
        """The third run books the open order's new fill and leaves the two sales for review."""
        await self.fill_orders_of_both_sides(is_killed_again=True)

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
        self.assert_in_the_database([], ["t-1", "t-2", "t-3"])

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

    async def test_a_clean_older_state_is_not_a_crash_report(self):
        order_id = await self.leave_a_partly_filled_order()
        state = self.state()
        state.pop("run")
        state["booked_fill_progress"] = {}
        self.state_path.write_text(json.dumps(state), encoding="utf-8")
        await self.start_ladder("first.yml", usdt="959.98", xmr="4")
        self.assert_took_nothing_over()
        self.assert_ledger("4", "259.98")
        self.assertEqual([], self.strategy.controllers["ladder"].create_actions_proposal())
        self.set_order_status("Cancelled", "4", client_id=order_id)
        await self.status_cycle()
        await self.stop_with("nothing_to_book")
        self.assertNotIn("run", self.state())

    async def test_an_order_whose_row_names_no_controller(self):
        order_id = await self.leave_a_partly_filled_order()
        with self.sql.get_new_session() as session, session.begin():
            session.query(Order).update({"controller_id": None, "executor_id": None})
        self.fill(order_id, "t-2", "6")

        await self.start_ladder("first.yml", usdt="899.96", xmr="10")
        self.assert_waiting()
        self.assertIn(order_id, self.strategy.controllers["ladder"].to_format_status()[0])
        await self.status_cycle()
        self.assert_recorded_once(["t-2"])
        await self.stop_with("booked")
        self.assert_ledger("10", "199.96")


class TestEarlierTradesAreForReview(_LadderTestCase):
    """Ambiguous amounts cannot be used as a proxy for a durable list of trades."""

    async def test_different_old_sums_never_drive_an_automatic_booking(self):
        await self.start_ladder("old.yml", usdt="1000", xmr="0")
        await self.stop_ladder()
        for base, quote in (("2", "20"), ("2", "19"), ("2.00000001", "20"), ("0", "0")):
            with self.subTest(base=base, quote=quote):
                state = json.loads(self.state_path.read_text(encoding="utf-8"))
                state["run"] = {"id": "stopped", "started_at": self.now}
                state["booked_fill_progress"] = {"rung": {"base": base, "quote": quote, "fees": "0.02"}}
                self.state_path.write_text(json.dumps(state), encoding="utf-8")
                await self.start_ladder("old.yml", usdt="980", xmr="2")
                ladder = self.strategy.controllers["ladder"]
                self.assertIn("go_on stopped", ladder.to_format_status()[0])
                self.assertEqual([], ladder.create_actions_proposal())
                await self.stop_ladder()
                state = json.loads(self.state_path.read_text(encoding="utf-8"))
                self.assertEqual((0, 300), (Decimal(state["owned_base"]), Decimal(state["owned_quote"])))
                self.assertEqual("stopped", state["run"]["id"])
