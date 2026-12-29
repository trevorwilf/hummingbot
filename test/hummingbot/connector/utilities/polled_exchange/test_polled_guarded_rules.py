"""Order, balance and recording rules exercised through the plain stand-in and the real recorder."""

import errno
import json
from decimal import Decimal
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import ReadingTestCase
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect
from unittest.mock import patch

import aiohttp
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from hummingbot.connector.utilities.polled_exchange import polled_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange import polled_exchange_base
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledRefusalError
from hummingbot.core.data_type.cancellation_result import CancellationResult
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.model.order import Order
from hummingbot.model.trade_fill import TradeFill


class TestPlacing(ReadingTestCase):
    async def test_reset_after_acceptance_keeps_the_order_until_lookup_by_client_id(self):
        # ClientOSError is broader than ClientConnectorError. Adding it to _NOT_SENT_ERRORS
        # loses this order. Inject the reset after acceptance so the OS cannot choose the error.
        self.stand_in.lose_next_answer(PlainDialect.PLACE_PATH, has_headers=True)
        request = aiohttp.ClientSession.request
        resets = []

        async def reset_after_acceptance(session, *args, **kwargs):
            response = await request(session, *args, **kwargs)
            if response.url.path == PlainDialect.PLACE_PATH:
                resets.append(response.status)
                response.close()
                raise aiohttp.ClientOSError(errno.ECONNRESET, "Connection reset by peer")
            return response

        with patch.object(aiohttp.ClientSession, "request", reset_after_acceptance):
            order = await self.place()
        order_id = order.client_order_id
        self.assertEqual([200], resets)
        self.assertIn(order_id, self.stand_in.orders)
        self.assertEqual(OrderState.OPEN, order.current_state)
        self.assertEqual(CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID, order.exchange_order_id)
        self.assertIs(order, self.connector.in_flight_orders[order_id])
        await self.connector._update_balances()
        self.assertEqual(("USD", Decimal(101)), self.connector._holds[order_id])
        self.assertEqual(Decimal(799), self.connector.get_available_balance("USD"))
        saved = self.saved_orders()[order_id]
        self.assertEqual(CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID, saved["exchange_order_id"])
        token, held = saved["polled_hold"]
        self.assertEqual(("USD", Decimal(101)), (token, Decimal(held)))

        self.assertEqual(0, self.reads_of())
        self.assertTrue(await self.read())
        self.assertEqual(1, self.reads_of(order_id))
        self.assertEqual(self.stand_in.orders[order_id].exchange_order_id, order.exchange_order_id)
        self.assertEqual(order.exchange_order_id, self.saved_orders()[order_id]["exchange_order_id"])
        self.assertIs(order, self.connector.in_flight_orders[order_id])
        self.assertEqual(("USD", Decimal(101)), self.connector._holds[order_id])
        await self.connector._update_balances()
        self.assertNotIn(order_id, self.connector._holds)
        self.assertEqual(["BuyOrderCreatedEvent"], self.event_names)
        self.assertEqual(["POST"], [r.method for r in self.stand_in.requests_for(PlainDialect.PLACE_PATH)])
        self.assertEqual([order_id], [body["client_order_id"] for body in self.sent_orders()])

    async def buy_before_balance_failure(self, recover):
        # Delay scheduling only. The original coroutine still has all the arguments captured by buy.
        queued = []
        with patch.object(polled_exchange_base, "safe_ensure_future", queued.append):
            order_id = self.connector.buy(self.PAIR, Decimal(1), OrderType.LIMIT, Decimal(100))
        [placing] = queued
        before = len(self.stand_in.requests_for(PlainDialect.BALANCES_PATH))
        try:
            self.stand_in.refuse_next(PlainDialect.BALANCES_PATH, 500, "INTERNAL")
            with self.assertRaises(PolledRefusalError):
                await self.connector._update_balances()
            if recover:
                await self.connector._update_balances()
            reads = len(self.stand_in.requests_for(PlainDialect.BALANCES_PATH)) - before
            self.assertEqual(2 if recover else 1, reads)
            self.assertNotIn(order_id, self.connector.in_flight_orders)
            self.assertEqual([], self.sent_orders())
        finally:
            await polled_exchange_base.safe_ensure_future(placing)
        return await self.outcome_of(order_id)

    async def test_balance_failure_between_buy_and_the_first_step_of_its_task_stops_the_post(self):
        order = await self.buy_before_balance_failure(recover=False)
        self.assertEqual([], self.sent_orders())
        self.assertEqual(OrderState.FAILED, order.current_state)
        [failure] = self.failed.event_log
        self.assertEqual((order.client_order_id, "OrderNotSentError"), (failure.order_id, failure.error_type))
        self.assertIn("last request for the balances has failed", failure.error_message)
        self.assertNotIn(order.client_order_id, self.saved_orders())

    async def test_a_good_balance_read_before_the_task_starts_supersedes_the_failure(self):
        order = await self.buy_before_balance_failure(recover=True)
        self.assertEqual(OrderState.OPEN, order.current_state)
        self.assertEqual([order.client_order_id], [body["client_order_id"] for body in self.sent_orders()])
        self.assertEqual(self.stand_in.orders[order.client_order_id].exchange_order_id, order.exchange_order_id)


class TestSharedDollarLimit(ReadingTestCase):
    def new_connector(self, trading_pairs, **kwargs):
        limits = {"plain_polled": {"USD": Decimal("151.50")}}
        return super().new_connector(trading_pairs, balance_asset_limit=limits, **kwargs)

    async def assert_second_buy_respects_limit(self, first):
        # 101 USD including fees for COIN leaves 50.50 for OTHER. The exchange itself has ample funds.
        self.assertEqual(OrderState.OPEN, first.current_state)
        self.assertEqual(Decimal("50.50"), self.connector.get_available_balance("USD"))
        refused = await self.place(trading_pair=self.OTHER_PAIR, amount="10.0001", price="5")
        self.assertEqual(Decimal("10.0001"), refused.amount)
        self.assertEqual([first.client_order_id], [body["client_order_id"] for body in self.sent_orders()])
        self.assertEqual(OrderState.FAILED, refused.current_state)
        [failure] = self.failed.event_log
        self.assertEqual((refused.client_order_id, "OrderNotSentError"), (failure.order_id, failure.error_type))
        self.assertIn("limit that is set for USD", failure.error_message)
        self.assertIs(first, self.connector.in_flight_orders[first.client_order_id])

        fitting = await self.place(trading_pair=self.OTHER_PAIR, amount="10", price="5")
        self.assertEqual(OrderState.OPEN, fitting.current_state)
        self.assertEqual([first.client_order_id, fitting.client_order_id],
                         [body["client_order_id"] for body in self.sent_orders()])
        self.assertEqual([self.PAIR, self.OTHER_PAIR], [body["pair"] for body in self.sent_orders()])
        self.assertEqual(Decimal(0), self.connector.get_available_balance("USD"))

    async def test_two_pairs_share_the_limit_while_the_first_buy_has_a_hold(self):
        first = await self.place()
        self.assertIn(first.client_order_id, self.connector._holds)
        await self.assert_second_buy_respects_limit(first)

    async def test_two_pairs_share_the_limit_after_balances_have_replaced_the_hold(self):
        first = await self.place()
        self.stand_in.set_balance("USD", 1000, 799)
        await self.connector._update_balances()
        self.assertNotIn(first.client_order_id, self.connector._holds)
        await self.assert_second_buy_respects_limit(first)

    async def test_two_pairs_share_the_limit_while_the_first_outcome_is_unknown(self):
        first = await self.place_with_unknown_outcome()
        await self.connector._update_balances()
        self.assertIn(first.client_order_id, self.connector._holds)
        await self.assert_second_buy_respects_limit(first)
        self.assertEqual(CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID, first.exchange_order_id)


class TestCancelling(ReadingTestCase):
    def cancel_ids(self):
        return [json.loads(r.body)["client_order_id"] for r in self.stand_in.requests_for(PlainDialect.CANCEL_PATH)]

    async def test_cancel_all_before_the_first_pass_includes_a_restored_unanswered_placing(self):
        # Stop recording while the POST is already accepted. The only committed state is PENDING_CREATE.
        release = self.hold_the_answers()
        order_id = self.start_order()
        try:
            await self.until(lambda: order_id in self.answered)
            self.recorder.remove_market(self.connector)
        finally:
            release.set()
        await self.outcome_of(order_id)
        saved = self.saved_orders()[order_id]
        self.assertEqual(str(OrderState.PENDING_CREATE.value), saved["last_state"])
        self.assertIsNone(saved["exchange_order_id"])
        await self.restart()
        order = self.connector.in_flight_orders[order_id]
        self.assertTrue(order.is_pending_create)
        self.assertIsNone(order.exchange_order_id)
        self.assertIn(order_id, self.connector._holds)
        self.assertTrue(self.connector.CAN_CANCEL_BY_CLIENT_ORDER_ID)
        self.assertEqual(0, self.reads_of())
        before = len(self.stand_in.requests)

        results = await self.connector.cancel_all(10)
        self.assertEqual([order_id], self.cancel_ids())
        self.assertEqual([("POST", PlainDialect.CANCEL_PATH), ("GET", PlainDialect.ORDER_PATH)],
                         [(r.method, r.path) for r in self.stand_in.requests[before:]])
        self.assertEqual(1, self.reads_of(order_id))
        self.assertEqual([CancellationResult(order_id, True)], results)
        self.assertEqual(PlainDialect.CANCELED, self.stand_in.orders[order_id].state)
        self.assertEqual(OrderState.CANCELED, order.current_state)
        self.assertNotIn(order_id, self.connector.in_flight_orders)
        self.assertEqual(1, len(self.sent_orders()))

    async def test_public_cancel_selects_only_the_requested_order_of_the_pair(self):
        first = await self.place()
        target = await self.place()
        last = await self.place()
        order_id = target.client_order_id
        self.assertEqual(order_id, self.connector.cancel(self.PAIR, order_id))
        await self.until(lambda: any(order.is_cancelled for order in (first, target, last)))
        self.assertEqual([order_id], self.cancel_ids())
        self.assertEqual(["POST"], [r.method for r in self.stand_in.requests_for(PlainDialect.CANCEL_PATH)])
        self.assertEqual(1, self.reads_of(order_id))
        self.assertEqual(PlainDialect.CANCELED, self.stand_in.orders[order_id].state)
        self.assertEqual(OrderState.CANCELED, target.current_state)
        self.assertNotIn(order_id, self.connector.in_flight_orders)
        self.assertEqual(["BuyOrderCreatedEvent"] * 3 + ["OrderCancelledEvent"], self.event_names)
        self.assertEqual(order_id, self.events[-1].order_id)
        for other in (first, last):
            self.assertEqual(PlainDialect.OPEN, self.stand_in.orders[other.client_order_id].state)
            self.assertIs(other, self.connector.in_flight_orders[other.client_order_id])
            self.assertEqual(OrderState.OPEN, other.current_state)
            self.assertEqual(0, self.reads_of(other.client_order_id))


class LastStepTestCase(ReadingTestCase):
    async def book_last_step_after_restart(self):
        # The amounts are close enough for InFlightOrder.is_done even though a whole step remains.
        self.stand_in.dialect.amount_step = "0.00000001"
        self.stand_in.set_balance("COIN", 30, 30)
        await self.connector._update_trading_rules()
        await self.connector._update_balances()
        order = await self.place(TradeType.SELL, "20")
        order_id = order.client_order_id
        self.stand_in.fill(order_id, "19.99999999", "100", fee="0.25")
        self.assertTrue(await self.read())
        self.assertEqual(OrderState.PARTIALLY_FILLED, order.current_state)
        self.assertEqual(Decimal("19.99999999"), Decimal(self.saved_orders()[order_id]["executed_amount_base"]))
        # The fill event precedes the state transition. Save the PARTIALLY_FILLED state as well.
        self.assertTrue(self.connector._commit_tracking_states())

        self.restore()  # Inspect the saved hold before prepare asks for fresh balances.
        self.assertIn(order_id, self.connector.in_flight_orders)
        restored = self.connector.in_flight_orders[order_id]
        self.assertEqual(OrderState.PARTIALLY_FILLED, restored.current_state)
        self.assertEqual(("COIN", Decimal(20)), self.connector._holds[order_id])
        step = Decimal("0.00000001")
        self.assertEqual(step, restored.amount - restored.executed_amount_base)
        self.assertEqual({"COIN": step}, self.connector.in_flight_asset_balances(self.connector.in_flight_orders))
        self.stand_in.set_balance("COIN", "10.00000001", "10")
        await self.prepare()
        self.assertEqual(Decimal(10), self.connector.get_available_balance("COIN"))
        before = self.reads_of(order_id)
        self.assertTrue(await self.read())
        self.assertEqual(before + 1, self.reads_of(order_id))
        self.assertEqual([], self.events)
        self.assertIs(restored, self.connector.in_flight_orders[order_id])

        self.stand_in.fill(order_id, step, "100", fee="0")
        self.assertTrue(await self.read())
        self.assertTrue(await self.read())
        self.assertEqual(before + 2, self.reads_of(order_id))
        self.assertEqual(["OrderFilledEvent", "SellOrderCompletedEvent"], self.event_names)
        fill, completed = self.events
        self.assertEqual((order_id, f"{order_id}-20", step), (fill.order_id, fill.exchange_trade_id, fill.amount))
        self.assertEqual(Decimal(20), completed.base_asset_amount)
        self.assertEqual(Decimal(2000), completed.quote_asset_amount)
        self.assertEqual(OrderState.FILLED, restored.current_state)
        self.assertEqual(Decimal(20), restored.executed_amount_base)
        self.assertNotIn(order_id, self.connector.in_flight_orders)
        self.assertEqual(1, len(self.sent_orders()))
        with self.sql.get_new_session() as session:
            return restored, session.query(TradeFill).filter_by(order_id=order_id).all()


class TestLastStepAfterRestart(LastStepTestCase):
    async def test_last_step_is_tracked_held_polled_and_booked_once(self):
        restored, trades = await self.book_last_step_after_restart()
        order_id = restored.client_order_id
        ids = [f"{order_id}-19.99999999", f"{order_id}-20"]
        self.assertEqual(ids, list(restored.order_fills))
        self.assertEqual(Decimal("0.00000001"), restored.order_fills[ids[-1]].fill_base_amount)
        self.assertCountEqual(ids, [trade.exchange_trade_id for trade in trades])


class TestLastStepTradeRow(LastStepTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        restored, trades = await self.book_last_step_after_restart()
        last_id = f"{restored.client_order_id}-20"
        self.amounts = [t.amount for t in trades if t.exchange_trade_id == last_id]
        self.assertEqual(1, len(self.amounts))

    def test_the_trade_row_has_six_decimals_and_the_order_has_all_of_them(self):
        """Known limit: TradeFill.amount has six decimals, so the last 0.00000001 is a zero there. Nothing else may be there."""
        self.assertEqual([Decimal(0)], self.amounts)


class RecorderTestCase(ReadingTestCase):
    def fee_rows(self, order_id):
        with self.sql.get_new_session() as session:
            trades = session.query(TradeFill).filter_by(order_id=order_id).order_by(TradeFill.exchange_trade_id)
            rows = []
            for trade in trades:
                self.assertEqual(Decimal(0), Decimal(trade.trade_fee["percent"]))
                flat = [(fee["token"], Decimal(fee["amount"])) for fee in trade.trade_fee["flat_fees"]]
                rows.append((trade.exchange_trade_id, trade.trade_fee_in_quote, flat))
            return rows


class TestRecordedTrades(RecorderTestCase):
    async def test_trade_rows_keep_the_estimate_and_the_downward_fee_correction(self):
        order_id = (await self.place()).client_order_id
        self.stand_in.fill(order_id, "0.25", "100", fee="0.123456")
        self.assertTrue(await self.read())
        self.stand_in.fill(order_id, "0.25", "100")  # estimated at 1% of 25 USD
        self.assertTrue(await self.read())
        self.stand_in.fill(order_id, "0.5", "99")
        self.stand_in.change_next_answer(self.ORDER_PATH, fee="0.20", fee_token="USD")
        self.assertTrue(await self.read())
        self.assertEqual([
            (f"{order_id}-0.25", Decimal("0.123456"), [("USD", Decimal("0.123456"))]),
            (f"{order_id}-0.5", Decimal("0.25"), [("USD", Decimal("0.25"))]),
            (f"{order_id}-1", Decimal("-0.173456"), [("USD", Decimal("-0.173456"))]),
        ], self.fee_rows(order_id))

    async def test_the_flat_fee_has_all_decimals_and_the_quote_column_the_first_six(self):
        order_id = (await self.place()).client_order_id
        self.stand_in.fill(order_id, "1", "99", fee="0.1234567891")
        self.assertTrue(await self.read())
        self.assertEqual([(f"{order_id}-1", Decimal("0.123456"), [("USD", Decimal("0.1234567891"))])], self.fee_rows(order_id))

    async def test_trade_row_keeps_the_base_fee_and_converts_it_at_the_fill_price(self):
        order_id = (await self.place(price="100")).client_order_id
        self.stand_in.fill(order_id, "1", "97", fee="0.0025")
        self.stand_in.change_next_answer(self.ORDER_PATH, fee_token="COIN")
        self.assertTrue(await self.read())
        self.assertEqual([(f"{order_id}-1", Decimal("0.2425"), [("COIN", Decimal("0.0025"))])],
                         self.fee_rows(order_id))

    async def test_buy_and_sell_keep_their_own_side_in_orders_trades_and_readback(self):
        buy, sell = await self.place(TradeType.BUY), await self.place(TradeType.SELL)
        sides = [(buy.client_order_id, TradeType.BUY), (sell.client_order_id, TradeType.SELL)]
        for order_id, side in sides:
            self.assertEqual(side, self.recorder.get_recorded_order(order_id).trade_type)
            self.stand_in.fill(order_id, "1", "100", fee="0.17")
        self.assertTrue(await self.read())
        with self.sql.get_new_session() as session:
            for order_id, side in sides:
                self.assertEqual(side.name, session.get(Order, order_id).trade_type)
                trade = session.query(TradeFill).filter_by(order_id=order_id).one()
                self.assertEqual(side.name, trade.trade_type)
                recorded = self.recorder.get_recorded_order(order_id)
                self.assertEqual((order_id, side), (recorded.client_order_id, recorded.trade_type))
                self.assertEqual([f"{order_id}-1"], list(recorded.order_fills))


class MissedFillTestCase(RecorderTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.order_id = (await self.place()).client_order_id
        self.trade_id = f"{self.order_id}-1"
        self.stand_in.fill(self.order_id, "1", "98", fee="0.123456")
        failed = []

        def fail_first_insert(mapper, connection, trade):
            if trade.order_id == self.order_id and not failed:
                failed.append(trade.exchange_trade_id)
                raise OperationalError("INSERT INTO TradeFill", {}, Exception("database is locked"))

        event.listen(TradeFill, "before_insert", fail_first_insert)
        try:
            self.assertTrue(await self.read())
        finally:
            event.remove(TradeFill, "before_insert", fail_first_insert)
        self.assertEqual([self.trade_id], failed)
        self.assertEqual([], self.fee_rows(self.order_id))
        self.assertEqual(["BuyOrderCreatedEvent", "OrderFilledEvent", "BuyOrderCompletedEvent"], self.event_names)
        self.assertEqual("BuyOrderCompleted", self.recorder.get_recorded_end(self.order_id))
        self.assertNotIn(self.order_id, self.connector.in_flight_orders)

    def assert_recorded_once(self):
        self.assertEqual([(self.trade_id, Decimal("0.123456"), [("USD", Decimal("0.123456"))])],
                         self.fee_rows(self.order_id))
        order = self.recorder.get_recorded_order(self.order_id)
        self.assertEqual([self.trade_id], list(order.order_fills))
        self.assertEqual((Decimal(1), Decimal(98)), (order.executed_amount_base, order.executed_amount_quote))
        self.assertEqual({self.trade_id: Decimal("0.123456")}, self.recorder.get_recorded_fees(self.order_id))
        self.assertEqual("BuyOrderCompleted", self.recorder.get_recorded_end(self.order_id))
        with self.sql.get_new_session() as session:
            self.assertEqual("BuyOrderCompleted", session.get(Order, self.order_id).last_status)


class TestMissedFill(MissedFillTestCase):
    async def test_write_missed_records_restores_the_fill_once_and_preserves_the_end(self):
        for _ in range(2):
            self.recorder.write_missed_records()
            self.assert_recorded_once()
        await self.restart()
        self.assertNotIn(self.order_id, self.connector.in_flight_orders)
        self.assert_recorded_once()


class TestRestartBeforeRetry(MissedFillTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        # The completion transaction saved the fill in the order's tracking state.
        saved = self.saved_orders()[self.order_id]
        self.assertEqual(str(OrderState.FILLED.value), saved["last_state"])
        self.assertEqual([self.trade_id], list(saved["order_fills"]))
        await self.restart()
        self.assertNotIn(self.order_id, self.connector.in_flight_orders)
        self.assertTrue(await self.read())
        self.assertEqual(1, self.reads_of(self.order_id))  # Only the original report.
        self.assertEqual([], self.events)
        self.assertEqual("BuyOrderCompleted", self.recorder.get_recorded_end(self.order_id))
        self.assertEqual(1, len(self.sent_orders()))

    def test_a_restart_before_write_missed_records_finds_the_end_and_no_trade(self):
        """
        Known limit: the write that has failed is kept in memory only, so it is gone with the process. The order has its end,
        and the trade is missing. It is not there with a wrong fee, a wrong id or twice.
        """
        self.assertEqual([], self.fee_rows(self.order_id))
