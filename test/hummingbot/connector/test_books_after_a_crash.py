"""
What is in the books if the writing of a fill fails once, and the process ends before or after the next try.
"""
import sqlite3
import tempfile
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import ReadingTestCase, trade_id_of
from test.stack_files.stand_in_exchange import StandInExchange
from unittest.mock import patch

from bidict import bidict
from sqlalchemy import event

from hummingbot.client.config.client_config_map import ClientConfigMap
from hummingbot.client.config.config_helpers import ClientConfigAdapter
from hummingbot.connector.exchange.nonkyc import nonkyc_constants
from hummingbot.connector.exchange.nonkyc.nonkyc_exchange import NonkycExchange
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.model.market_state import MarketState
from hummingbot.model.sql_connection_manager import SQLConnectionManager, SQLConnectionType
from hummingbot.model.trade_fill import TradeFill
from hummingbot.strategy.strategy_py_base import StrategyPyBase


class InterruptedWrite(BaseException):
    """Interrupt the transaction without running the bot's ordinary error recovery."""


class _NonkycStandIn(StandInExchange):
    def _carry_out(self, path, parameters, body):
        # The connector omits the offset on the first page.
        if path == nonkyc_constants.ACCOUNT_TRADES_PATH_URL:
            parameters.setdefault("skip", "0")
        return super()._carry_out(path, parameters, body)


class _Strategy(StrategyPyBase):
    def tick(self, timestamp):
        pass


class FileBooks(ReadingTestCase):
    NONKYC_PAIR = "XMR-USDT"

    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "books.sqlite"
        self.recorder = None
        await super().asyncSetUp()

    def start_recorder(self, *connectors):
        if self.recorder is not None:
            # Detach listeners and cancel timers. A crash does not run the core's final retry.
            self.recorder.stop()
            self.sql.engine.dispose()
            self.assertTrue(self.path.is_file())
        self.sql = SQLConnectionManager(
            ClientConfigAdapter(ClientConfigMap()), SQLConnectionType.TRADE_FILLS, db_path=str(self.path))
        self.addCleanup(self.sql.engine.dispose)
        super().start_recorder(*connectors)

    async def asyncTearDown(self):
        self.recorder.stop()
        await super().asyncTearDown()

    def nonkyc_market(self):
        if not hasattr(self, "nonkyc"):
            self.nonkyc = _NonkycStandIn(self)
            self.nonkyc.fills_at_once = Decimal(0)
            self.patch(nonkyc_constants, "REST_URL", self.nonkyc.host + "/api/")
        market = NonkycExchange(self.nonkyc.key, self.nonkyc.secret, trading_pairs=[self.NONKYC_PAIR],
                                trading_required=False)
        self.addAsyncCleanup(market._web_assistants_factory.close)
        market._set_current_timestamp(self.now)
        market._set_trading_pair_symbol_map(bidict({"XMR/USDT": self.NONKYC_PAIR}))
        market._trading_rules[self.NONKYC_PAIR] = TradingRule(
            self.NONKYC_PAIR, min_price_increment=Decimal("0.01"), min_base_amount_increment=Decimal("0.0001"))
        market._account_balances["USDT"] = market._account_available_balances["USDT"] = Decimal("1000")
        return market

    async def place_nonkyc(self, market, order_id):
        await market._create_order(trade_type=TradeType.BUY, order_id=order_id, trading_pair=self.NONKYC_PAIR,
                                   amount=Decimal("10"), order_type=OrderType.LIMIT, price=Decimal("10"))
        await self.until(lambda: order_id in market.in_flight_orders
                         and not market.in_flight_orders[order_id].is_pending_create, seconds=3)
        return self.nonkyc.orders[market.in_flight_orders[order_id].exchange_order_id]

    @contextmanager
    def interrupt(self, table, error=InterruptedWrite):
        """Fail the actual SQL for one table only. Keep the order of attempted writes as evidence."""
        writes = []

        def before_write(connection, cursor, statement, parameters, context, many):
            if context.isinsert or context.isupdate:
                target = context.compiled.statement.table.name
                writes.append(target)
                if target == table.__tablename__:
                    raise error("write interrupted")

        engine = self.sql.engine
        event.listen(engine, "before_cursor_execute", before_write)
        try:
            yield writes
        finally:
            event.remove(engine, "before_cursor_execute", before_write)

    def trades(self):
        with self.sql.get_new_session() as session:
            return {row.exchange_trade_id: (row.order_id, row.amount, row.trade_fee_in_quote)
                    for row in session.query(TradeFill)}


class TestFailedFill(FileBooks):
    async def test_nonkyc_does_not_save_a_failed_trade_as_processed(self):
        market = self.nonkyc_market()
        self.start_recorder(market)
        self.assertTrue(await market._update_order_fills_from_trades())
        market._set_current_timestamp(self.now + 120)
        order = await self.place_nonkyc(market, "first")
        before = self.saved_orders()
        key = market._PROCESSED_TRADE_IDS_STATE_KEY
        self.assertTrue(before[key][0].startswith(market._FILLS_WATERMARK_STATE_PREFIX))
        self.nonkyc.add_trade(order, "1", self.nonkyc._now_ms())
        trade_id = self.nonkyc.trades[0]["id"]
        with self.interrupt(TradeFill, OSError) as writes:
            self.assertTrue(await market._update_order_fills_from_trades())
            self.assertIn("TradeFill", writes)
        self.assertIn(trade_id, market.tracking_states[key])
        self.assertNotEqual(before[key][0], market.tracking_states[key][0])
        await self.place_nonkyc(market, "other")
        saved = self.saved_orders()
        self.assertIn("other", saved)
        self.assertEqual(before[key], saved[key])
        self.assertEqual(before["first"], saved["first"])
        self.assertEqual({}, self.trades())
        await self.check_nonkyc_replay(trade_id)

    async def test_first_checkpoint_after_a_failed_fill_keeps_the_order_without_the_fill(self):
        market = self.nonkyc_market()
        self.start_recorder(market)
        with self.without_saves():
            order = await self.place_nonkyc(market, "first")
        self.assertEqual({}, self.saved_orders())
        self.nonkyc.add_trade(order, "1", self.nonkyc._now_ms())
        trade_id = self.nonkyc.trades[0]["id"]
        with self.interrupt(TradeFill, OSError) as writes:
            self.assertTrue(await market._update_order_fills_from_trades())
            self.assertIn("TradeFill", writes)
        await self.place_nonkyc(market, "other")
        saved = self.saved_orders()
        self.assertIn("other", saved)
        self.assertEqual(order["id"], saved["first"]["exchange_order_id"])
        self.assertEqual({}, saved["first"]["order_fills"])
        self.assertEqual({}, saved["first"]["fill_sources"])
        for key in ("executed_amount_base", "executed_amount_quote", "cumulative_fee_paid_quote"):
            self.assertEqual(Decimal(0), Decimal(saved["first"][key]))
        self.assertEqual({}, self.trades())
        await self.check_nonkyc_replay(trade_id)

    async def check_nonkyc_replay(self, trade_id):
        for before in (0, 1):
            restarted = self.nonkyc_market()
            self.start_recorder(restarted)
            self.recorder.restore_market_states(self.CONFIG_FILE, restarted)
            self.assertEqual({"first", "other"}, set(restarted.in_flight_orders))
            order = restarted.in_flight_orders["first"]
            self.assertEqual(Decimal(before), order.executed_amount_base)
            self.assertTrue(await restarted._update_order_fills_from_trades())
            self.assertEqual({trade_id}, set(order.order_fills))
            self.assertEqual(Decimal(1), order.executed_amount_base)
            self.assertEqual({trade_id: ("first", Decimal(1), Decimal("0.02"))}, self.trades())
        self.assertEqual(2, len(self.nonkyc.bodies(nonkyc_constants.CREATE_ORDER_PATH_URL)))

    async def test_periodic_retry_waits_for_a_sqlite_lock_only_once_per_round(self):
        order_ids = [(await self.place()).client_order_id for _ in range(2)]
        with self.interrupt(TradeFill, OSError):
            for order_id in order_ids:
                self.stand_in.fill(order_id, "0.2", "100", fee="0.01")
                self.report(order_id)
        self.assertEqual(2, len(self.recorder._missed_records))
        attempts = []

        def count_writes(connection, cursor, statement, parameters, context, many):
            if context.isinsert or context.isupdate:
                cursor.execute("PRAGMA busy_timeout = 0")
                attempts.append(statement)

        lock = sqlite3.connect(self.path)
        event.listen(self.sql.engine, "before_cursor_execute", count_writes)
        try:
            lock.execute("BEGIN IMMEDIATE")
            self.recorder._retry_handle.cancel()
            self.recorder._retry_missed_records()
            self.assertEqual(1, len(attempts))
            self.assertEqual(2, len(self.recorder._missed_records))
            self.assertIsNotNone(self.recorder._retry_handle)
        finally:
            lock.close()
            event.remove(self.sql.engine, "before_cursor_execute", count_writes)
        self.recorder._retry_handle.cancel()
        self.recorder._retry_missed_records()
        self.assertEqual({}, self.recorder._missed_records)
        await self.restart()
        self.assertTrue(await self.read())
        self.assertEqual({trade_id_of(order_id, Decimal("0.2")): (order_id, Decimal("0.2"), Decimal("0.01"))
                          for order_id in order_ids}, self.trades())

    async def test_a_completed_order_and_another_placement_cannot_overtake_the_fill(self):
        order_id = (await self.place()).client_order_id
        self.stand_in.fill(order_id, "0.25", "100", fee="0.01")
        self.assertTrue(await self.read())
        before = self.saved_orders()[order_id]
        with self.interrupt(TradeFill, OSError) as writes:
            self.stand_in.fill(order_id, "0.75", "100", fee="0.03")
            self.assertTrue(await self.read())
        self.assertIn("TradeFill", writes)
        self.assertNotIn(order_id, self.connector.in_flight_orders)
        other = (await self.place()).client_order_id
        self.assertIn(other, self.saved_orders())
        self.assertEqual(before, self.saved_orders()[order_id])
        self.assertIsNone(self.recorder.get_recorded_end(order_id))
        self.assertEqual(1, len(self.trades()))

        await self.restart()
        self.assertEqual({order_id, other}, set(self.connector.in_flight_orders))
        self.assertTrue(await self.read())
        self.assertEqual("BuyOrderCompleted", self.recorder.get_recorded_end(order_id))
        await self.restart()
        self.assertTrue(await self.read())
        self.assertEqual({other}, set(self.connector.in_flight_orders))
        self.assertEqual({
            trade_id_of(order_id, Decimal("0.25")): (order_id, Decimal("0.25"), Decimal("0.01")),
            trade_id_of(order_id, Decimal("1")): (order_id, Decimal("0.75"), Decimal("0.03")),
        }, self.trades())
        self.assertEqual(1, len(self.sent_orders(order_id)))

    async def test_one_try_is_enough_if_the_end_of_an_order_comes_before_its_fill(self):
        order_id = (await self.place()).client_order_id
        with self.interrupt(TradeFill, OSError):
            self.stand_in.fill(order_id, "1", "100", fee="0.04")
            self.assertTrue(await self.read())
        missed = self.recorder._missed_records
        self.assertEqual(2, len(missed))
        self.recorder._missed_records = dict(reversed(missed.items()))
        self.recorder.write_missed_records()
        self.assertEqual({}, self.recorder._missed_records)
        self.assertEqual("BuyOrderCompleted", self.recorder.get_recorded_end(order_id))
        self.assertEqual({trade_id_of(order_id, Decimal("1")): (order_id, Decimal("1"), Decimal("0.04"))}, self.trades())

    async def test_the_last_try_says_what_is_lost(self):
        order_id = (await self.place()).client_order_id
        with self.interrupt(TradeFill, OSError):
            self.stand_in.fill(order_id, "1", "100", fee="0.04")
            self.assertTrue(await self.read())
            with self.assertLogs(level="ERROR") as logs, self.assertRaises(RuntimeError):
                self.recorder.write_missed_records()
        self.assertTrue(any("OrderFilledEvent" in line and order_id in line for line in logs.output), logs.output)
        trade_id = trade_id_of(order_id, Decimal("1"))
        self.assertTrue(any(f"order {order_id}" in line and f"trades {trade_id}." in line for line in logs.output), logs.output)

    async def test_the_recorder_puts_no_order_without_a_fingerprint_together(self):
        order_id = (await self.place()).client_order_id
        with self.interrupt(TradeFill, OSError):
            self.stand_in.fill(order_id, "1", "100", fee="0.04")
            self.assertTrue(await self.read())
        # As if the transaction had worked, and only its answer had been lost: the order has ended and is not saved any more.
        with self.sql.get_new_session() as session, session.begin():
            row, = session.query(MarketState)
            row.saved_state = {key: value for key, value in row.saved_state.items() if key != order_id}
        self.assertTrue(self.connector._commit_tracking_states())
        self.assertNotIn(order_id, self.saved_orders())
        await self.restart()
        self.assertIsNotNone((await self.place()).exchange_order_id)

    async def test_idle_retry_keeps_trying_and_commits_both_partial_fills_before_restart(self):
        self.assertLessEqual(MarketsRecorder._RETRY_INTERVAL, 60)
        self.patch(MarketsRecorder, "_RETRY_INTERVAL", 0.02)
        order_id = (await self.place()).client_order_id
        before = self.saved_orders()[order_id]
        with self.interrupt(TradeFill, OSError) as writes:
            for amount in ("0.2", "0.3"):
                self.stand_in.fill(order_id, amount, "100", fee="0.01")
                self.report(order_id)
            attempts = writes.count("TradeFill")
            await self.until(lambda: writes.count("TradeFill") >= attempts + 2, seconds=3)
            self.assertTrue(self.connector._commit_tracking_states())
            self.assertEqual(before, self.saved_orders()[order_id])
            self.assertEqual({}, self.trades())
        await self.until(lambda: len(self.trades()) == 2, seconds=3)

        await self.restart()
        self.assertEqual(Decimal("0.5"), self.connector.in_flight_orders[order_id].executed_amount_base)
        self.stand_in.fill(order_id, "0.5", "100", fee="0.02")
        self.assertTrue(await self.read())
        self.assertEqual({
            trade_id_of(order_id, Decimal("0.2")): (order_id, Decimal("0.2"), Decimal("0.01")),
            trade_id_of(order_id, Decimal("0.5")): (order_id, Decimal("0.3"), Decimal("0.01")),
            trade_id_of(order_id, Decimal("1")): (order_id, Decimal("0.5"), Decimal("0.02")),
        }, self.trades())
        self.assertEqual(1, len(self.sent_orders(order_id)))
