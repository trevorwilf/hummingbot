"""The Python tools of the owner in scripts/owner.

Almost every test runs a whole tool. The exchange is a stand-in on this computer (stand_in_exchange.py), the database is
a SQLite file, and the journal of the ladder is made with the ladder's own code. After each run the output is searched
for keys, tokens, addresses, ids and names, see ToolTest.run_tool.
"""

import asyncio
import contextlib
import io
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import yaml
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from controllers._shared.purse_ledger import PurseLedger
from controllers.market_making.range_inventory_ladder import RangeInventoryLadderConfig, RangeInventoryLadderController
from hummingbot.core.data_type.common import PriceType
from hummingbot.model import HummingbotBase
from hummingbot.model.bot_run import BotRun
from hummingbot.model.order import Order
from hummingbot.model.order_status import OrderStatus
from hummingbot.model.position import Position
from hummingbot.model.trade_fill import TradeFill
from hummingbot.remote_iface.mqtt import mqtt_serialize
from test.stack_files.stand_in_exchange import StandInExchange

OWNER_FOLDER = Path(__file__).resolve().parents[2] / "scripts" / "owner"
if str(OWNER_FOLDER) not in sys.path:
    sys.path.insert(0, str(OWNER_FOLDER))

import check_ladder_state  # noqa: E402
import check_positions  # noqa: E402
import compare_fills  # noqa: E402
import funded_test  # noqa: E402
import nonkyc_account  # noqa: E402
import open_orders  # noqa: E402
import tool_output  # noqa: E402
import watch_first_cycles  # noqa: E402

TOOLS = (open_orders, compare_fills, check_ladder_state, check_positions, funded_test, watch_first_cycles)
CONTROLLER_ID = "ladder_of_somebody_1"
OPENED = 1_000_000  # seconds: when the journal of the ladder begins

# What a key, a token, an id, an address or a name can look like.
LOOKS_SECRET = re.compile(
    r"(?=[A-Za-z_-]*\d)[A-Za-z0-9_-]{16,}|[0-9a-fA-F]{12,}|\d+\.\d+\.\d+\.\d+|0x[0-9a-fA-F]+|@|://|::|HBOT|HBXT|[\\/]")


class ToolTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory(prefix="hb tools ")
        self.addCleanup(holder.cleanup)
        self.folder = Path(holder.name).resolve()
        self.secrets = [CONTROLLER_ID, self.folder.name]

    def use_exchange(self):
        exchange = StandInExchange(self)
        for patcher in (
            patch.object(nonkyc_account, "BASE_URL", exchange.url),
            patch.dict(os.environ, {"NONKYC_API_KEY": exchange.key, "NONKYC_API_SECRET": exchange.secret}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.exchange = exchange
        return exchange

    def run_tool(self, tool, *arguments, output=None):
        """Run a tool as its last line does, and return its exit code and what it has printed."""
        output = output or io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = tool_output.run(tool.main, [str(argument) for argument in arguments])
        printed = output.getvalue()
        self.assert_no_secrets(printed)
        return code, printed

    def assert_no_secrets(self, printed):
        self.assertIsNone(LOOKS_SECRET.search(printed), printed)
        known = self.secrets + (self.exchange.secrets() if hasattr(self, "exchange") else [])
        self.assertEqual([], [secret for secret in known if secret in printed])
        self.assertNotIn("held back", printed)

    def database(self, *rows, name="copy of the bot.sqlite"):
        path = self.folder / name
        engine = create_engine(f"sqlite:///{path}")
        tables = [model.__table__ for model in (Order, OrderStatus, TradeFill, Position, BotRun)]
        HummingbotBase.metadata.create_all(engine, tables=tables)
        with Session(engine) as session:
            session.add_all(rows)
            session.commit()
        engine.dispose()
        return path


def order_row(client_id, exchange_order_id=None, controller_id=CONTROLLER_ID, executor_id=None, created=1,
              symbol="XMR-USDT"):
    return Order(
        id=client_id, config_file_path="", strategy="", market="nonkyc", symbol=symbol, base_asset="XMR",
        quote_asset="USDT", creation_timestamp=created, order_type="LIMIT", amount=Decimal(1), price=Decimal(400),
        last_status="", last_update_timestamp=1, exchange_order_id=exchange_order_id, controller_id=controller_id,
        executor_id=executor_id)


def fill_row(client_id, amount):
    return TradeFill(
        config_file_path="", strategy="", market="nonkyc", symbol="XMR-USDT", base_asset="XMR", quote_asset="USDT",
        timestamp=1, order_id=client_id, trade_type="BUY", order_type="LIMIT", price=Decimal(400),
        amount=Decimal(amount), trade_fee={}, exchange_trade_id=secrets.token_hex(12))


def position_row(controller_id, side, amount, connector="nonkyc", pair="XMR-USDT"):
    zero = Decimal(0)
    return Position(
        id=secrets.token_hex(8), controller_id=controller_id, connector_name=connector, side=side, trading_pair=pair,
        timestamp=1, volume_traded_quote=zero, amount=Decimal(amount), breakeven_price=zero, unrealized_pnl_quote=zero,
        realized_pnl_quote=zero, cum_fees_quote=zero)


# -- The ladder's files -----------------------------------------------------------

LADDER_CONFIG = {
    "id": CONTROLLER_ID, "controller_name": "range_inventory_ladder", "controller_type": "market_making",
    "connector_name": "nonkyc", "trading_pair": "XMR-USDT", "total_amount_quote": 170, "max_fund_value_quote": 100000,
    "buy_prices": [321, 318, 315], "buy_amounts_pct": [1, 1, 1], "sell_prices": [350, 355, 360],
    "sell_amounts_pct": [1, 1, 1], "min_order_quote": 5, "cooldown_time": 3600, "event_refresh_enabled": False,
    "fee_rate": 0,
}


def ladder_state(**changes):
    state = {
        "schema_version": 10, "controller_name": "range_inventory_ladder", "controller_type": "market_making",
        "controller_id": CONTROLLER_ID, "connector_name": "nonkyc", "trading_pair": "XMR-USDT", "base_asset": "XMR",
        "quote_asset": "USDT", "initialized": True, "reserve_quote_balance": "0", "reserve_base_balance": "0",
        "initial_managed_quote": "100", "initial_claimed_base_amount": "0.2", "initial_reference_price": "335",
        "initialized_timestamp": str(OPENED), "owned_quote": "100", "owned_base": "0.2", "seed_value_quote": "167",
        "tracked_fill_executor_ids": [], "purse_initialized": True,
    }
    state.update(changes)
    return {name: value for name, value in state.items() if value is not None}


def write_state(path, **changes):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ladder_state(**changes)), encoding="utf-8")
    return path


def write_journal(path, base="0", last_booking=OPENED):
    """A journal as the ladder makes it: its opening, and the sum of the fills that were booked since then."""
    journal = PurseLedger(
        path, controller_id=CONTROLLER_ID, controller_name="range_inventory_ladder", trading_pair="XMR-USDT")
    journal.create()
    amounts = (
        "owned_quote", "owned_base", "seed_value_quote", "reference_price", "wallet_quote_total", "wallet_base_total",
        "unavailable_quote", "unavailable_base", "contributed_opening_quote", "earned_opening_quote")
    epoch_id = journal.next_epoch_id()
    journal.append("opening_epoch", {
        **{name: "0" for name in amounts}, "epoch_id": epoch_id, "opening_basis_quality": "current_equity_only",
        "predecessor": None, "note": None}, ts=OPENED)
    journal.update_fills_rollup(
        epoch_id=epoch_id, d_base=Decimal(base), d_quote=Decimal(0), d_fees=Decimal(0), fills=1, ts=last_booking)
    journal.save()
    return path


def run_real_ladder(state, journal, quote=Decimal(0), base=Decimal(0), moments=(0,), orders=None):
    """Run the cycles of a real ladder at these moments, in seconds, with copies of its files. Its wallet has `quote`
    USDT and `base` XMR more than its books, and its connector has these open orders. Returns the ladder, and what the
    bot sends about it after each cycle."""
    clock, reports = [0.0], []
    wallet = {"USDT": 100 + quote, "XMR": Decimal("0.2") + base}
    provider = MagicMock()
    provider.time.side_effect = lambda: clock[0]
    provider.get_price_by_type.side_effect = lambda _, __, kind: {
        PriceType.MidPrice: Decimal(300), PriceType.BestBid: Decimal(299), PriceType.BestAsk: Decimal(301)}[kind]
    provider.get_balance.side_effect = lambda _, asset: wallet[asset]
    provider.get_available_balance.side_effect = lambda _, asset: wallet[asset]
    provider.get_connector.return_value = MagicMock(in_flight_orders=orders or {})
    with tempfile.TemporaryDirectory() as folder:
        data = Path(folder) / "data"
        data.mkdir()
        (data / "state.json").write_bytes(state.read_bytes())
        (data / "state.purse.json").write_bytes(journal.read_bytes())
        old_folder = os.getcwd()
        os.chdir(folder)
        try:
            clock[0] = 2_000_000.0
            ladder = RangeInventoryLadderController(
                RangeInventoryLadderConfig(**LADDER_CONFIG, state_file_name="state.json", diagnostic_log_enabled=False),
                market_data_provider=provider, actions_queue=MagicMock())
            ladder._emit_structured = MagicMock()
            for moment in moments:
                clock[0] = 2_000_000.0 + moment
                asyncio.run(ladder.update_processed_data())
                ladder._refresh_unowned_order_guard()  # the ladder does this before it proposes orders
                report = {"performance": {}, "custom_info": ladder.get_custom_info()}
                reports.append(mqtt_serialize({CONTROLLER_ID: report}))
        finally:
            os.chdir(old_folder)
    return ladder, reports


# -- What all tools share ---------------------------------------------------------


class TestWhatAllToolsShare(ToolTest):
    def test_only_numbers_times_and_fixed_texts_are_printed(self):
        name = "somebody"

        def print_a_text(_):
            tool_output.say("an answer of the server", name)

        code, printed = self.run_tool(SimpleNamespace(main=print_a_text))
        self.assertEqual((2, "fail: an unexpected error of the type TypeError\n"), (code, printed))

    def test_an_error_prints_its_type_and_not_its_text(self):
        def fail(_):
            raise OSError(f"cannot connect to 203.0.113.7 with {secrets.token_hex(16)}")

        code, printed = self.run_tool(SimpleNamespace(main=fail))
        self.assertEqual((2, "fail: an unexpected error of the type OSError\n"), (code, printed))

    def test_a_line_that_looks_like_a_secret_is_held_back(self):
        for text in (secrets.token_hex(16) + "7", "at 203.0.113.7", "owner@mail.example", "postgresql://"):
            with self.subTest(text=text), contextlib.redirect_stdout(io.StringIO()) as output:
                tool_output.say(text, 1)
                self.assertEqual("A line was held back, because it looked like it has a secret.\n", output.getvalue())

    def test_wrong_arguments_are_not_repeated(self):
        key = secrets.token_hex(16)
        for tool in TOOLS:
            with self.subTest(tool=tool.__name__), contextlib.redirect_stdout(io.StringIO()) as output:
                with contextlib.redirect_stderr(output), self.assertRaises(SystemExit) as end:
                    tool_output.run(tool.main, ["--pair", key, key])
                self.assertEqual(2, end.exception.code)
                self.assertEqual("fail: the arguments are not right, see --help\n", output.getvalue())

    def test_a_time_needs_its_time_zone(self):
        self.assertEqual(0, tool_output.moment("1970-01-01T01:00:00+01:00").timestamp())
        with self.assertRaises(ValueError):
            tool_output.moment("2026-12-28T09:30:00")

    def test_each_tool_starts_by_itself_from_any_folder(self):
        # Python only knows the folder of the tool then. The tools have to find the code of the bot themselves.
        started = {tool.__name__: subprocess.Popen(
            [sys.executable, str(OWNER_FOLDER / f"{tool.__name__}.py"), "--help"], cwd=self.folder,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for tool in TOOLS}
        ended = {name: (*process.communicate(), process.returncode) for name, process in started.items()}
        for name, (printed, errors, code) in ended.items():
            with self.subTest(tool=name):
                self.assertEqual(0, code, errors)
                self.assertIn("usage:", printed)

    def test_the_database_can_be_read_without_the_tables_of_the_other_tools(self):
        # In these tests every table is known. A tool by itself has to name each one that its query needs.
        database = self.database(BotRun(id="run", started_ts_ms=5), order_row("HBOT-1", created=7, controller_id=None))
        program = (
            "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); import watch_first_cycles; "
            "print(watch_first_cycles.read_database(Path(sys.argv[2]), 0))")
        result = subprocess.run(
            [sys.executable, "-c", program, str(OWNER_FOLDER), str(database)], cwd=self.folder, capture_output=True,
            text=True, timeout=110)
        self.assertEqual("(5, 1, 0)", result.stdout.strip(), result.stderr)


# -- open_orders.py ---------------------------------------------------------------


class TestOpenOrders(ToolTest):
    def test_the_counts(self):
        exchange = self.use_exchange()
        for client_id, symbol in (
            ("HBOT-1", "XMR/USDT"), ("HBOT-2", "XMR/USDT"), ("by hand", "XMR/USDT"), ("", "XMR/USDT"),
            ("HBOT-3", "BTC/USDT"),
        ):
            exchange.add_order(client_id, symbol)
        exchange.add_order("HBOT-4", is_active=False)
        code, printed = self.run_tool(open_orders, "--pair", "XMR-USDT")
        self.assertEqual(0, code)
        self.assertEqual(
            ["open orders of all pairs: 5", "open orders of the pair: 4", "of these with a client id of the bot: 2",
             "the list may be incomplete: no", "result: pass"], printed.splitlines())
        # One request, after the one for the time of the exchange.
        self.assertEqual(
            [("GET", "/time", "", ""), ("GET", "/account/orders", "limit=3000&status=active", "")], exchange.requests)

    def test_a_list_as_long_as_its_limit_may_be_incomplete(self):
        exchange = self.use_exchange()
        for number in range(3001):
            exchange.add_order(f"HBOT-{number}")
        code, printed = self.run_tool(open_orders, "--pair", "XMR-USDT")
        self.assertEqual(1, code)
        self.assertIn("open orders of the pair: 3000", printed)
        self.assertIn("the list may be incomplete: yes", printed)

    def test_an_error_of_the_exchange_leaves_only_its_numbers(self):
        exchange = self.use_exchange()
        exchange.refuse_next("/account/orders", 503, 503)
        code, printed = self.run_tool(open_orders, "--pair", "XMR-USDT")
        self.assertEqual((2, "fail: the exchange answered with an error, HTTP 503, code 503\n"), (code, printed))
        exchange.lose_next_answer("/account/orders")
        code, printed = self.run_tool(open_orders, "--pair", "XMR-USDT")
        self.assertEqual((2, "fail: the exchange gave no answer that can be read\n"), (code, printed))

    def test_the_key_comes_only_from_the_environment(self):
        exchange = self.use_exchange()
        del os.environ["NONKYC_API_SECRET"]
        code, printed = self.run_tool(open_orders, "--pair", "XMR-USDT")
        self.assertEqual(2, code)
        self.assertIn("have to be set in the environment", printed)
        self.assertEqual([], exchange.requests)


# -- compare_fills.py -------------------------------------------------------------


class TestCompareFills(ToolTest):
    """If a test says nothing else, an order buys. Order number n has one trade, OPENED + n seconds, of 0.01 XMR."""

    def setUp(self):
        super().setUp()
        self.use_exchange()
        self.rows, self.booked = {}, {}

    def add_order(self, number, controller_id=CONTROLLER_ID, executor_id=None, client_id=None, amounts=("0.01",),
                  side="buy"):
        client_id = client_id or f"HBOT-{number}"
        executor_id = executor_id or f"executor-{number}"
        order = self.exchange.add_order(client_id, side=side, quantity="1", is_active=False)
        for amount in amounts:
            self.exchange.add_trade(order, amount, (OPENED + number) * 1000)
        total = sum(Decimal(amount) for amount in amounts)
        self.rows[number] = [
            order_row(client_id, order["id"], controller_id, executor_id), *(fill_row(client_id, a) for a in amounts)]
        entry = self.booked.setdefault(executor_id, {"base": "0", "quote": "0", "fees": "0"})
        entry["base"] = str(Decimal(entry["base"]) + total)
        return order

    def compare(self, since=OPENED, journal_base="0", last_booking=OPENED):
        state = write_state(self.folder / "copy" / "ladder.json", booked_fill_progress=self.booked)
        journal = self.folder / "copy" / "ladder.purse.json"
        if not journal.exists():
            write_journal(journal, base=journal_base, last_booking=last_booking)
        database = self.database(*(row for rows in self.rows.values() for row in rows))
        before = {path: path.read_bytes() for path in (state, journal, database)}
        code, printed = self.run_tool(
            compare_fills, "--since", f"1970-01-12T13:46:{since - OPENED + 40:02}Z", "--pair", "XMR-USDT",
            "--state", state, "--journal", journal, "--database", database)
        self.assertEqual(before, {path: path.read_bytes() for path in before})
        return code, printed.splitlines()

    def test_one_missing_and_one_different_fill_among_many_right_ones(self):
        for number in range(1, 41):
            self.add_order(number)
        # The books miss the last order and have half of number 5. The database misses number 9 and has half of 11.
        del self.booked["executor-40"]
        self.booked["executor-5"]["base"] = "0.005"
        self.rows[9] = self.rows[9][:1]
        self.rows[11][1].amount = Decimal("0.005")
        code, lines = self.compare(journal_base="0.385", last_booking=OPENED + 39)
        self.assertEqual(1, code)
        self.assertEqual([
            "trades of the pair since that time: 40", "orders of the ladder with such trades: 40",
            "orders of anybody else with such trades: 0",
            "books: right: 38", "books: missing: 1", "books: amount that is missing: 0.01", "books: different: 1",
            "books: amount that is different: 0.005", "books: no longer listed: 0",
            "books: amount that is no longer listed: 0",
            "database: right: 38", "database: missing: 1", "database: amount that is missing: 0.01",
            "database: different: 1", "database: amount that is different: 0.005",
            "journal: difference of all fills since its last opening: 0.015",
            "journal: has all fills since its last opening: no", "result: fail",
        ], lines)
        # Only the doubtful orders were asked for again.
        asked = [path for _, path, _, _ in self.exchange.requests if path.startswith("/getorderwithtrades")]
        self.assertEqual(3, len(asked))

    def test_501_trades_are_all_seen(self):
        for number in range(501):
            self.add_order(number)
        # Between the two pages a new trade pushes the others down, so the second page repeats one.
        other = self.exchange.add_order("HBOT-other", symbol="BTC/USDT", is_active=False)
        self.exchange.arrivals.append(self.exchange.new_trade(other, "1", (OPENED + 999) * 1000))
        code, lines = self.compare(journal_base="5.01")
        self.assertEqual(0, code, lines)
        self.assertIn("trades of the pair since that time: 501", lines)
        self.assertIn("books: right: 501", lines)
        self.assertIn("database: right: 501", lines)
        self.assertIn("journal: has all fills since its last opening: yes", lines)
        pages = [query for _, path, query, _ in self.exchange.requests if path == "/account/trades"]
        self.assertEqual([f"limit=500&since={OPENED * 1000}&skip={skip}" for skip in (0, 500)], pages)

    def test_an_order_with_trades_from_before_the_time_is_asked_for_as_a_whole(self):
        order = self.add_order(1, amounts=("0.01", "0.02"))
        self.exchange.trades[1]["timestamp"] = (OPENED - 100) * 1000
        code, lines = self.compare(since=OPENED + 1)
        self.assertEqual(0, code, lines)
        self.assertIn("trades of the pair since that time: 1", lines)
        self.assertIn("books: right: 1", lines)
        self.assertIn("database: right: 1", lines)
        paths = [path for _, path, _, _ in self.exchange.requests]
        self.assertEqual(1, paths.count(f"/getorderwithtrades/{order['id']}"))

    def test_an_executor_with_two_orders_is_compared_as_one(self):
        self.add_order(1, executor_id="executor")
        self.add_order(2, executor_id="executor")
        self.exchange.trades[1]["timestamp"] = (OPENED - 100) * 1000  # the first order is not in the answer
        code, lines = self.compare(since=OPENED + 1)
        self.assertEqual(0, code, lines)
        self.assertIn("books: right: 1", lines)

    def test_an_order_that_the_books_have_dropped_is_decided_by_the_journal(self):
        for reason, since, journal_base, code, answer in (
            ("the journal has everything", OPENED, "0.03", 0, "yes"),
            ("the journal lacks a fill", OPENED, "0.02", 1, "no"),
            ("the time is after the opening of the journal", OPENED + 1, "0.03", 1, "unknown"),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                for number in (1, 2, 3):
                    self.add_order(number)
                del self.booked["executor-1"]
                result, lines = self.compare(since=since, journal_base=journal_base, last_booking=OPENED + 3)
                self.assertEqual(code, result, lines)
                self.assertIn("books: missing: 0", lines)
                self.assertIn("books: no longer listed: 1", lines)
                self.assertIn(f"journal: has all fills since its last opening: {answer}", lines)

    def test_a_sale_counts_against_the_buys_in_the_journal(self):
        # The state file has the amount of a sale without a sign. The journal has the sum of buys less sales.
        for reason, journal_base, code, answer in (
            ("the journal has both", "0.02", 0, "yes"),
            ("the journal lacks the sale", "0.03", 1, "no"),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                self.add_order(1, amounts=("0.03",))
                self.add_order(2, amounts=("0.01",), side="sell")
                result, lines = self.compare(journal_base=journal_base, last_booking=OPENED + 2)
                self.assertEqual(code, result, lines)
                self.assertIn("books: right: 2", lines)
                self.assertIn("database: right: 2", lines)
                self.assertIn(f"journal: has all fills since its last opening: {answer}", lines)

    def test_orders_of_anybody_else_are_left_out(self):
        self.add_order(1)
        self.add_order(2, controller_id="another_ladder_1")
        self.add_order(3, client_id="by hand")
        self.rows[3] = []
        code, lines = self.compare(journal_base="0.01")
        self.assertEqual(0, code, lines)
        self.assertIn("orders of the ladder with such trades: 1", lines)
        self.assertIn("orders of anybody else with such trades: 2", lines)

    def test_an_order_of_the_bot_that_the_database_does_not_know(self):
        self.add_order(1)
        self.rows[1] = []
        code, lines = self.compare(journal_base="0.01")
        self.assertEqual(1, code)
        self.assertIn("database: missing: 1", lines)

    def test_a_wrong_or_damaged_file_is_refused(self):
        self.add_order(1)
        self.compare()
        copy = self.folder / "copy"
        for reason, name, data, message in (
            ("a damaged state", "ladder.json", b"{", "the state file cannot be read"),
            ("another pair", "ladder.json", json.dumps(ladder_state(trading_pair="SUN-USDT")).encode(), "another pair"),
            ("a damaged journal", "ladder.purse.json", b"{}", "the journal cannot be read"),
            ("no database", "../copy of the bot.sqlite", b"nothing", "the database cannot be read"),
        ):
            with self.subTest(reason=reason):
                original = (copy / name).read_bytes()
                (copy / name).write_bytes(data)
                code, printed = self.run_tool(
                    compare_fills, "--since", "1970-01-12T13:46:40Z", "--pair", "XMR-USDT", "--state",
                    copy / "ladder.json", "--journal", copy / "ladder.purse.json", "--database",
                    self.folder / "copy of the bot.sqlite")
                (copy / name).write_bytes(original)
                self.assertEqual(2, code)
                self.assertIn(message, printed)


# -- check_positions.py -----------------------------------------------------------


class TestCheckPositions(ToolTest):
    def test_a_controller_with_both_sides_is_found(self):
        database = self.database(
            position_row("ladder_a", "BUY", "1.5"), position_row("ladder_a", "SELL", "0.7"),
            position_row("ladder_b", "BUY", "2"),
            # The two sides of a futures market, and of two pairs, are different positions.
            position_row("ladder_c", "BUY", "3", connector="nonkyc_perpetual"),
            position_row("ladder_c", "SELL", "3", connector="nonkyc_perpetual"),
            position_row("ladder_d", "BUY", "4"), position_row("ladder_d", "SELL", "4", pair="SUN-USDT"),
        )
        self.secrets += ["ladder_a", "ladder_b"]
        before = database.read_bytes()
        code, printed = self.run_tool(check_positions, "--database", database)
        self.assertEqual(1, code)
        self.assertEqual([
            "rows that were read: 7", "controllers with a BUY and a SELL row for one pair: 1",
            "  number 1, BUY rows: 1", "  number 1, BUY amount: 1.5", "  number 1, SELL rows: 1",
            "  number 1, SELL amount: 0.7", "result: fail",
        ], printed.splitlines())
        code, printed = self.run_tool(check_positions, "--database", database, "--pair", "SUN-USDT")
        self.assertEqual(0, code)
        self.assertIn("rows that were read: 1", printed)
        self.assertEqual(before, database.read_bytes())

    def test_a_database_that_cannot_be_read_is_no_pass(self):
        (self.folder / "empty.sqlite").write_bytes(b"")
        for name, message in (("empty.sqlite", "cannot be read"), ("no such file", "does not exist")):
            with self.subTest(name=name):
                code, printed = self.run_tool(check_positions, "--database", self.folder / name)
                self.assertEqual(2, code)
                self.assertIn(message, printed)

    def test_the_address_of_the_database_is_not_printed(self):
        # Nothing listens there. The error of the driver would name the address and the user.
        password = secrets.token_hex(8)
        self.secrets.append(password)
        with patch.dict(os.environ, {"DATABASE_URL": f"postgresql+asyncpg://somebody:{password}@127.0.0.1:1/bots"}):
            code, printed = self.run_tool(check_positions)
        self.assertEqual((2, "fail: the database cannot be read\n"), (code, printed))


# -- check_ladder_state.py --------------------------------------------------------


class TestCheckLadderState(ToolTest):
    def setUp(self):
        super().setUp()
        self.copy = self.folder / "a copy"
        self.state = write_state(self.copy / "ladder.json")
        self.journal = write_journal(self.copy / "ladder.purse.json")
        self.config = self.copy / "ladder.yml"
        self.config.write_text(yaml.safe_dump(LADDER_CONFIG), encoding="utf-8")

    def check(self, *arguments, journal=True):
        """Run the tool, and see that it has changed and added nothing, and that no controller was started."""
        before = {path: path.read_bytes() for path in self.folder.rglob("*") if path.is_file()}
        old_folder = os.getcwd()
        given = ["--state", self.state, "--config", self.config, *arguments]
        if journal:
            given += ["--journal", self.journal]
        with patch.object(RangeInventoryLadderController, "start") as start:
            code, printed = self.run_tool(check_ladder_state, *given)
        start.assert_not_called()
        self.assertEqual(before, {path: path.read_bytes() for path in self.folder.rglob("*") if path.is_file()})
        self.assertEqual(old_folder, os.getcwd())
        return code, printed.splitlines()

    def test_a_state_that_loads(self):
        self.assertEqual(
            (0, ["state: loads as it is", "journal: loads", "the copies are unchanged: yes", "result: pass"]),
            self.check())

    def test_a_state_that_would_be_migrated(self):
        write_state(self.state, schema_version=9, owned_quote=None, owned_base=None, seed_value_quote=None)
        code, lines = self.check()
        self.assertEqual(0, code)
        self.assertEqual("state: would be migrated", lines[0])

    def test_a_state_that_would_be_set_aside(self):
        for reason, changes in (
            ("it is not complete", {"reserve_quote_balance": None}),
            ("it is not complete", {"initialized": False}),
            ("its version is not supported", {"schema_version": 5}),
            ("it belongs to another ladder", {"controller_id": "another_ladder_1"}),
            ("it belongs to another ladder", {"trading_pair": "SUN-USDT"}),
            ("it has a time in the future", {"initialized_timestamp": str(int(time.time()) + 10 ** 6)}),
            ("a value in it is not valid", {"owned_quote": "-1"}),
            ("a value in it is not valid", {"booked_fill_progress": {"somebody": {"base": "x"}}}),
        ):
            with self.subTest(changes=changes):
                write_state(self.state, **changes)
                code, lines = self.check("--quote-difference", "-1")
                self.assertEqual(1, code)
                self.assertEqual(["state: would be set aside", f"reason: {reason}"], lines[:2])
                self.assertFalse(any(line.startswith("wallet:") for line in lines))
        self.state.write_bytes(b'{"schema_version": 10, "contr')
        self.assertEqual("reason: it is damaged", self.check()[1][1])

    def test_the_journal(self):
        code, lines = self.check(journal=False)
        self.assertEqual(1, code)
        self.assertIn("journal: it is missing, the ladder would place no new orders", lines)
        write_state(self.state, purse_initialized=None)
        code, lines = self.check(journal=False)
        self.assertEqual(0, code)
        self.assertIn("journal: there is none, the ladder would start one", lines)
        self.journal.write_bytes(self.journal.read_bytes()[:-20])
        code, lines = self.check()
        self.assertEqual(1, code)
        self.assertIn("journal: it cannot be loaded, the ladder would place no new orders", lines)

    def test_a_file_in_place_is_refused(self):
        in_place = write_state(self.folder / "bot" / "data" / "ladder.json")
        owned = write_state(self.folder / "elsewhere" / "ladder.json")
        Path(f"{owned}.owner").write_bytes(b"{}")
        for state in (in_place, owned, in_place.parent / ".." / "data" / "ladder.json"):
            with self.subTest(state=state):
                self.state = state
                code, lines = self.check()
                self.assertEqual(2, code)
                self.assertIn("copy it to another folder", lines[0])

    def test_a_configuration_that_cannot_be_loaded(self):
        for text in ("", yaml.safe_dump({**LADDER_CONFIG, "buy_prices": "somebody"})):
            with self.subTest(text=text):
                self.config.write_text(text, encoding="utf-8")
                self.assertEqual((2, ["fail: the configuration cannot be loaded"]), self.check())

    def _books_of_the_real_ladder(self, quote, base, seconds):
        """The cash and the coins that the ladder has in its books, some time after it began with such a wallet."""
        ladder, _ = run_real_ladder(self.state, self.journal, quote, base, moments=(0, seconds))
        outflow = [record for record in ladder._purse.records() if record["kind"] == "reanchor"]
        books = Decimal(ladder._state["owned_quote"]), Decimal(ladder._state["owned_base"])
        return books, [record["classification"] == "undeclared_outflow" for record in outflow]

    def test_the_answer_about_the_wallet_is_what_the_ladder_does(self):
        threshold = Decimal("0.5")  # the default of the configuration, like the 120 seconds
        for quote, base, lowers, outflow in (
            ("-0.5", "0", False, None),
            ("-0.6", "0", True, False),
            ("-6", "0", True, True),
            ("0", "-0.001", False, None),
            ("0", "-0.002", True, False),
            ("0.6", "0", False, None),
        ):
            with self.subTest(quote=quote, base=base):
                code, lines = self.check("--quote-difference", quote, "--base-difference", base, "--price", "300")
                self.assertEqual(0, code)
                self.assertIn(f"wallet: it lowers its books to the wallet: {'yes' if lowers else 'no'}", lines)
                warns = Decimal(quote) > threshold
                self.assertIn(f"wallet: it warns once in its log about a surplus: {'yes' if warns else 'no'}", lines)
                self.assertIn(
                    f"wallet: the ladder ignores this difference: {'no' if lowers or warns else 'yes'}", lines)

                before = Decimal(100), Decimal("0.2")
                after = 100 + min(Decimal(quote), 0), Decimal("0.2") + min(Decimal(base), 0)
                self.assertEqual((before, []), self._books_of_the_real_ladder(Decimal(quote), Decimal(base), 119))
                books, outflows = self._books_of_the_real_ladder(Decimal(quote), Decimal(base), 120)
                self.assertEqual(after if lowers else before, books)
                if lowers:
                    self.assertIn("wallet: it does so after this many seconds: 120", lines)
                    self.assertIn(
                        f"wallet: the journal then has an undeclared outflow: {'yes' if outflow else 'no'}", lines)
                    self.assertEqual([outflow], outflows)

    def test_a_difference_in_the_base_asset_needs_its_price(self):
        code, lines = self.check("--base-difference", "-0.1")
        self.assertEqual(2, code)
        self.assertIn("needs the --price", lines[0])


# -- funded_test.py ---------------------------------------------------------------


class TestFundedTest(ToolTest):
    def setUp(self):
        super().setUp()
        self.use_exchange()
        self.spend_file = self.folder / "spend file.json"
        for name, seconds in (("END_SECONDS", 0.4), ("POLL_SECONDS", 0.02), ("SETTLE_SECONDS", 0)):
            patcher = patch.object(funded_test, name, seconds)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_test(self, *arguments, output=None, fill_seconds=120):
        with patch.object(funded_test, "FILL_SECONDS", fill_seconds):
            return self.run_tool(
                funded_test, "--pair", "XMR-USDT", "--spend-file", self.spend_file, *arguments, output=output)

    def created(self):
        return [(body["side"], body["quantity"], body["price"]) for body in self.exchange.bodies("/createorder")]

    def spent(self):
        orders = json.loads(self.spend_file.read_text(encoding="utf-8"))["orders"]
        return [(order["order"], order["usd"]) for order in orders]

    def test_without_live_it_only_shows_the_plan(self):
        code, printed = self.run_test()
        self.assertEqual(0, code)
        self.assertEqual([
            "plan: a limit buy at the best ask, for USD: 2",
            "plan: then a limit sale at the best bid of what it bought, orders in all: 2",
            "plan: both orders together stay below USD: 5",
            "plan: an order that has not filled is cancelled after seconds: 120",
            "plan: orders that are used up already: 0", "plan: orders are sent: no", "result: pass",
        ], printed.splitlines())
        self.assertEqual([], self.exchange.requests)
        self.assertFalse(self.spend_file.exists())

    def test_the_plan_is_printed_before_the_first_request(self):
        output, seen = io.StringIO(), []
        self.exchange.on_request = lambda: seen.append(output.getvalue())
        self.assertEqual(0, self.run_test("--live", output=output)[0])
        self.assertIn("plan: orders are sent: yes\n", seen[0])
        self.assertEqual(6, seen[0].count("plan: "))

    def test_a_buy_and_the_sale_of_what_it_bought(self):
        written = []
        self.exchange.on_request = lambda: written.append(self.spent() if self.spend_file.exists() else None)
        code, printed = self.run_test("--live")
        self.assertEqual(0, code, printed)
        self.assertEqual([("buy", "0.0050", "400"), ("sell", "0.0050", "399")], self.created())
        self.assertEqual([("buy", "2.0000"), ("sale", "1.9950")], self.spent())
        # Each amount was in the file when its order arrived.
        arrivals = [number for number, request in enumerate(self.exchange.requests) if request[1] == "/createorder"]
        self.assertEqual([[("buy", "2.0000")], [("buy", "2.0000"), ("sale", "1.9950")]], [written[n] for n in arrivals])
        client_ids = [body["userProvidedId"] for body in self.exchange.bodies("/createorder")]
        self.assertEqual(2, len(set(client_ids)))
        for client_id in client_ids:
            self.assertTrue(client_id.startswith("HBXT-") and len(client_id) <= 32, client_id)
        for line in (
            "buy: filled completely: yes", "buy: filled amount in the base asset: 0.005",
            "buy: filled amount in USD: 2", "buy: fee: 0.004", "sale: filled completely: yes",
            "sale: filled amount in USD: 1.995",
        ):
            self.assertIn(line, printed.splitlines())
        self.assertNotIn("/cancelorder", [path for _, path, _, _ in self.exchange.requests])

    def test_a_third_order_is_refused(self):
        self.assertEqual(0, self.run_test("--live")[0])
        code, printed = self.run_test("--live")
        self.assertEqual(2, code)
        self.assertIn("a third one is refused", printed)
        self.assertEqual(2, len(self.created()))
        spend_file = funded_test.SpendFile(self.spend_file)
        with self.assertRaises(tool_output.ToolError):
            spend_file.add("buy", "XMR-USDT", Decimal("0.01"))
        self.assertEqual(2, len(self.spent()))

    def test_an_amount_above_the_limit_is_refused(self):
        with patch.object(funded_test, "BUY_USD", Decimal(6)):
            code, printed = self.run_test("--live")
        self.assertEqual(2, code)
        self.assertIn("would pass the limit of 5 USD, it was not sent", printed)
        self.assertEqual([], self.created())
        # The sale counts as well. The price has gone up a lot after the buy.
        self.exchange.prices["bids"] = Decimal(500)
        with patch.object(funded_test, "BUY_USD", Decimal(3)):
            code, printed = self.run_test("--live")
        self.assertEqual(2, code)
        self.assertIn("would pass the limit of 5 USD, it was not sent", printed)
        self.assertEqual(["buy"], [side for side, _, _ in self.created()])

    def test_a_damaged_spend_file_is_refused(self):
        buy = {"order": "buy", "pair": "XMR-USDT", "usd": "2"}
        for content in (
            "", "{", "[]", "{}", json.dumps({"version": 2, "orders": []}), json.dumps({"version": 1, "orders": None}),
            json.dumps({"version": 1, "orders": [{**buy, "usd": "NaN"}]}),
            json.dumps({"version": 1, "orders": [{**buy, "usd": "-2"}]}),
            json.dumps({"version": 1, "orders": [{**buy, "usd": "5.01"}]}),
            json.dumps({"version": 1, "orders": [buy, buy]}),
        ):
            with self.subTest(content=content):
                self.spend_file.write_text(content, encoding="utf-8")
                code, printed = self.run_test("--live")
                self.assertEqual((2, "fail: the spend file is damaged, nothing was sent\n"), (code, printed))
                self.assertEqual([], self.exchange.requests)
                self.assertEqual(content, self.spend_file.read_text(encoding="utf-8"))

    def test_a_spend_file_that_is_gone_or_old_after_its_first_use_is_refused(self):
        self.assertEqual(0, self.run_test("--live")[0])
        for old_content in (None, json.dumps({"version": 1, "orders": []})):
            with self.subTest(old_content=old_content):
                self.spend_file.unlink()
                if old_content:
                    self.spend_file.write_text(old_content, encoding="utf-8")
                code, printed = self.run_test("--live")
                self.assertEqual(2, code)
                self.assertIn("the exchange has an order of this test that is not in the spend file", printed)
                self.assertEqual(2, len(self.created()))
                self.assertEqual(bool(old_content), self.spend_file.exists())
                self.spend_file.touch()

    def test_a_spend_file_that_cannot_be_written_sends_nothing(self):
        with patch.object(funded_test.os, "replace", side_effect=OSError("no space left on device")):
            code, printed = self.run_test("--live")
        self.assertEqual(2, code)
        self.assertIn("the spend file cannot be written, the order was not sent", printed)
        self.assertEqual([], self.created())
        self.assertEqual([self.spend_file], list(self.folder.iterdir()))

    def test_a_buy_that_does_not_fill_is_cancelled_by_its_id(self):
        self.exchange.fills_at_once = Decimal(0)
        code, printed = self.run_test("--live", fill_seconds=0)
        self.assertEqual(1, code, printed)
        self.assertIn("buy: cancelled by this tool, because it did not fill in time: yes", printed)
        self.assertIn("sale: there is enough to sell: no", printed)
        self.assertEqual(1, len(self.created()))
        self.assertEqual([{"id": order_id} for order_id in self.exchange.orders], self.exchange.bodies("/cancelorder"))
        self.assertFalse(any(order["isActive"] for order in self.exchange.orders.values()))
        self.assertNotIn("/cancelallorders", [path for _, path, _, _ in self.exchange.requests])

    def test_what_a_cancelled_buy_has_bought_is_sold(self):
        self.exchange.fills_at_once = Decimal("0.6")
        code, printed = self.run_test("--live", fill_seconds=0)
        self.assertEqual(1, code, printed)
        self.assertEqual([("buy", "0.0050", "400"), ("sell", "0.0030", "399")], self.created())

    def test_an_order_that_fills_after_a_while_is_not_cancelled(self):
        self.exchange.fills_at_once = Decimal(0)

        def fill_the_open_order():
            looks = [path for _, path, _, _ in self.exchange.requests if path.startswith("/getorderwithtrades")]
            for order in self.exchange.orders.values():
                if order["isActive"] and len(looks) % 5 == 4:
                    self.exchange.add_trade(order, order["quantity"], 1)
                    order.update(isActive=False, status="Filled")

        self.exchange.on_request = fill_the_open_order
        code, printed = self.run_test("--live")
        self.assertEqual(0, code, printed)
        self.assertEqual(["buy", "sell"], [side for side, _, _ in self.created()])
        self.assertEqual([], self.exchange.bodies("/cancelorder"))

    def test_an_order_whose_answer_was_lost_is_found_again(self):
        self.exchange.lose_next_answer("/createorder")
        code, printed = self.run_test("--live")
        self.assertEqual(0, code, printed)
        self.assertEqual(["buy", "sell"], [side for side, _, _ in self.created()])

    def test_a_refused_order_ends_the_test(self):
        self.exchange.refuse_next("/createorder", 400, 20001)
        code, printed = self.run_test("--live")
        self.assertEqual(2, code)
        self.assertIn("the exchange answered with an error, HTTP 400, code 20001", printed)
        # It counts as used up all the same. The next run looks for it and sends no other buy.
        code, printed = self.run_test("--live")
        self.assertEqual(2, code)
        self.assertIn("the exchange does not know the order", printed)
        self.assertEqual(1, len(self.created()))

    def test_an_interrupted_tool_cancels_its_order_and_can_go_on(self):
        self.exchange.fills_at_once = Decimal("0.6")
        with patch.object(funded_test.time, "sleep", side_effect=[KeyboardInterrupt, None, None, None]):
            code, printed = self.run_test("--live")
        self.assertEqual(2, code)
        self.assertIn("the tool was interrupted. Its order has ended", printed)
        self.assertFalse(any(order["isActive"] for order in self.exchange.orders.values()))
        self.exchange.fills_at_once = Decimal(1)
        code, printed = self.run_test("--live")
        self.assertEqual([("buy", "0.0050", "400"), ("sell", "0.0030", "399")], self.created())
        self.assertIn("sale: filled completely: yes", printed)

    def test_the_limit_is_in_usd(self):
        code, printed = self.run_tool(funded_test, "--pair", "XMR-BTC", "--spend-file", self.spend_file, "--live")
        self.assertEqual(2, code)
        self.assertEqual([], self.exchange.requests)


# -- watch_first_cycles.py --------------------------------------------------------


def ladder_report(pair="XMR-USDT", **changes):
    """What a healthy ladder reports. Two of them own 100 of the 210 USDT each."""
    return {"performance": {}, "custom_info": {
        "strategy": "range_inventory_ladder", "connector": "nonkyc", "trading_pair": pair, "reference_price": "300",
        "managed_quote_total": "100", "managed_base_total": "0.2", "total_quote_balance": "210",
        "total_base_balance": "0.2", "accounting_degraded": "False", "state_recovery_reason": "",
        "unowned_connector_orders": {"count": 0}, "session_elapsed_s": "50",
        "purse": {"purse_ready": True, "reanchor_count": 3}, **changes}}


class StandInBroker:
    """Hands out messages and then stays silent. It has no way to publish, so a tool that tries to send one fails."""

    def __init__(self, messages):
        self.topics = []
        self._messages = messages

    def __call__(self, **_):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def subscribe(self, topic):
        self.topics.append(topic)

    @property
    async def messages(self):
        for topic, message in self._messages:
            yield SimpleNamespace(topic=topic, payload=json.dumps(message).encode())
        await asyncio.Event().wait()


class TestStopRules(ToolTest):
    def setUp(self):
        super().setUp()
        self.output = io.StringIO()
        redirect = contextlib.redirect_stdout(self.output)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)
        self.rules = watch_first_cycles.StopRules(0)
        self.now = 0

    def report(self, seconds=1, **changes):
        self.now += seconds
        elapsed = changes.pop("session_elapsed_s", str(50 + self.now))
        wallet = changes.pop("total_quote_balance", "210")  # both ladders see the same one
        message = {
            CONTROLLER_ID: ladder_report(session_elapsed_s=elapsed, total_quote_balance=wallet, **changes),
            "another_ladder_1": ladder_report(
                "SUN-USDT", session_elapsed_s=str(50 + self.now), total_quote_balance=wallet),
        }
        self.rules.receive("performance", json.dumps(message), self.now)

    def log(self, text, level="ERROR"):
        message = {"timestamp": 1, "msg": text, "level_no": 40, "level_name": level, "logger_name": "a.logger"}
        self.rules.receive("log", json.dumps(message), self.now)

    def stops(self):
        self.assert_no_secrets(self.output.getvalue())
        return re.findall(r"^STOP - (.*): \d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC$", self.output.getvalue(), re.M)

    def test_every_rule_fires_once_and_stays(self):
        def too_little_in_the_wallet():
            self.report(total_quote_balance="198.9")
            self.report(150, total_quote_balance="198.9")

        def the_same_error():
            for number in range(3):
                self.log(f"Order HBOT-{number}a failed at {number}:00 with {number}.5")

        def a_new_run():
            self.report(session_elapsed_s="500")
            self.report(session_elapsed_s="2")

        for rule, trigger in (
            ("an order without an owner", lambda: self.report(unowned_connector_orders={"count": 1})),
            ("an order without an owner", lambda: self.rules.database((1, 2, 0))),
            ("a rejected order", lambda: self.rules.database((1, 0, 1))),
            ("a balance that does not add up", too_little_in_the_wallet),
            ("a balance that does not add up", lambda: self.report(accounting_degraded="True")),
            ("a balance that does not add up", lambda: self.report(state_recovery_reason="corrupt_state")),
            ("a balance that does not add up",
             lambda: self.report(purse={"purse_ready": True, "reanchor_count": 4})),
            ("an error that repeats", the_same_error),
            ("a restart", a_new_run),
            ("a restart", lambda: self.rules.database((2, 0, 0))),
        ):
            with self.subTest(rule=rule):
                self.setUp()
                self.report()
                self.rules.database((1, 0, 0))
                self.assertEqual([], self.stops())
                trigger()
                self.assertEqual([rule], self.stops())
                # Everything is well again, and then it happens once more. The rule stays and is not printed again.
                self.report()
                self.rules.database((2 if rule == "a restart" else 1, 0, 0))
                trigger()
                self.report()
                self.assertEqual([rule], self.rules.fired)
                self.assertEqual([rule], self.stops())

    def test_a_report_of_the_real_ladder(self):
        # The other tests make up their reports. Here the ladder itself makes them, and the bot puts them into its form.
        order = SimpleNamespace(
            trading_pair="XMR-USDT", is_done=False, client_order_id="HBOT-1", exchange_order_id="1", controller_id=None,
            amount=Decimal(1), executed_amount_base=Decimal(0), trade_type=None, price=Decimal(300))
        for reason, base, orders, fired in (
            ("everything is right", "0", {}, []),
            # The ladder lowers its books after 120 seconds. The rule itself would wait for 150.
            ("coins are missing in the wallet", "-0.1", {}, ["a balance that does not add up"]),
            ("an order that no executor has", "0", {"HBOT-1": order}, ["an order without an owner"]),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                moments = (0, 60, 119, 120, 121, 200)
                _, reports = run_real_ladder(
                    write_state(self.folder / "ladder.json"), write_journal(self.folder / "ladder.purse.json"),
                    base=Decimal(base), moments=moments, orders=orders)
                for moment, report in zip(moments, reports):
                    self.rules.receive("performance", report, moment)
                self.assertEqual((0, 6, 1), (self.rules.unreadable, self.rules.reports, self.rules.ladders))
                self.assertEqual((fired, fired), (self.rules.fired, self.stops()))

    def test_what_is_no_reason_to_stop(self):
        self.report(purse={"purse_ready": False, "reanchor_count": 0})  # the ladder has not loaded its journal yet
        self.report()
        self.report(total_quote_balance="100")  # a fill has reached the books, but the wallet only a moment later
        self.report(100, total_quote_balance="100")
        self.report(100)
        self.report(total_quote_balance="100")
        self.report(100, total_quote_balance="199.5")  # less than 1 USD
        self.report(200, total_quote_balance="199.5")
        self.report(session_elapsed_s="0")  # the ladder has no price
        self.report()
        self.rules.receive("performance", json.dumps({CONTROLLER_ID: {}}), self.now)  # the end of the bot
        for text in ("one error", "one error", "another error", "a third error"):
            self.log(text)
        for _ in range(5):
            self.log("the same warning", level="WARNING")
        self.rules.database((None, 0, 0))
        self.rules.database((None, 0, 0))
        self.assertEqual(([], []), (self.rules.fired, self.stops()))
        self.assertEqual(0, self.rules.unreadable)

    def test_reports_that_stay_away_are_named_once(self):
        self.report()
        for now in (30, 61, 70, 200):
            self.rules.look_for_silence(now)
        self.report(300)
        lines = [line.split(":")[0] for line in self.output.getvalue().splitlines()]
        self.assertEqual(["first report", "no reports for a minute", "the reports are back"], lines)
        self.assertTrue(self.rules.was_silent)

    def test_a_message_that_cannot_be_read_is_counted(self):
        self.rules.receive("performance", b"{", 1)
        self.rules.receive("performance", json.dumps({CONTROLLER_ID: ladder_report(session_elapsed_s="x")}), 1)
        self.rules.receive("log", b"[]", 1)
        self.assertEqual(3, self.rules.unreadable)


class TestWatchFirstCycles(ToolTest):
    def watch(self, messages, database):
        broker = StandInBroker(messages)
        with patch.object(watch_first_cycles.aiomqtt, "Client", broker), \
                patch.object(watch_first_cycles, "_minutes", lambda _: 0.01), \
                patch.object(watch_first_cycles, "TICK_SECONDS", 0.02), \
                patch.object(watch_first_cycles, "DATABASE_SECONDS", 0.05):
            code, printed = self.run_tool(
                watch_first_cycles, "--bot", "bot-1", "--minutes", "1", "--database", database)
        return code, printed.splitlines(), broker

    def test_a_healthy_start(self):
        # What happened in the run before does not count.
        database = self.database(
            BotRun(id="old", started_ts_ms=1000), BotRun(id="new", started_ts_ms=5000),
            order_row("HBOT-1", created=2000, controller_id=None), order_row("HBOT-2", created=6000),
            OrderStatus(order_id="HBOT-1", timestamp=2000, status="OrderFailure"),
            OrderStatus(order_id="HBOT-2", timestamp=6000, status="OrderCancelled"))
        before = database.read_bytes()
        code, lines, broker = self.watch([("hbot/bot-1/performance", {CONTROLLER_ID: ladder_report()})] * 3, database)
        self.assertEqual(0, code, lines)
        self.assertRegex(lines[0], r"^first report: ")
        self.assertEqual([
            "summary: minutes that were watched: 0", "summary: watched until the end: yes", "summary: reports: 3",
            "summary: messages that could not be read: 0", "summary: ladders: 1",
            "summary: reports stayed away for a time: no", "summary: the database could always be read: yes",
            "summary: STOP - an order without an owner: no", "summary: STOP - a rejected order: no",
            "summary: STOP - a balance that does not add up: no", "summary: STOP - an error that repeats: no",
            "summary: STOP - a restart: no", "result: pass",
        ], lines[1:])
        self.assertEqual(["hbot/bot-1/performance", "hbot/bot-1/log"], broker.topics)
        self.assertEqual(before, database.read_bytes())

    def test_the_database_fires_rules(self):
        database = self.database(
            BotRun(id="new", started_ts_ms=5000), order_row("HBOT-1", created=6000, controller_id=None),
            OrderStatus(order_id="HBOT-1", timestamp=6000, status="OrderFailure"))
        code, lines, _ = self.watch([("hbot/bot-1/performance", {CONTROLLER_ID: ladder_report()})], database)
        self.assertEqual(1, code)
        self.assertIn("summary: STOP - an order without an owner: yes", lines)
        self.assertIn("summary: STOP - a rejected order: yes", lines)
        self.assertEqual(1, sum(line.startswith("STOP - a rejected order: ") for line in lines))

    def test_without_reports_it_does_not_pass(self):
        code, lines, _ = self.watch([], self.database(BotRun(id="new", started_ts_ms=5000)))
        self.assertEqual(1, code)
        self.assertIn("summary: reports: 0", lines)

    def test_a_wrong_database_is_an_error_at_once(self):
        code, lines, broker = self.watch([], self.folder / "no such file")
        self.assertEqual((2, ["fail: the file of the database does not exist"]), (code, lines))
        self.assertEqual([], broker.topics)


if __name__ == "__main__":
    unittest.main()
