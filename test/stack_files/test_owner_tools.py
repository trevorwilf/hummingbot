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
import threading
import time
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import yaml
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from controllers._shared.purse_ledger import PurseLedger, purse_path_for_state
from controllers.market_making.range_inventory_ladder import RangeInventoryLadderConfig, RangeInventoryLadderController
from hummingbot.connector.exchange.nonkyc.nonkyc_exchange import NonkycExchange
from hummingbot.core.data_type.common import OrderType, PriceType, TradeType
from hummingbot.core.data_type.trade_fee import TokenAmount, TradeFeeBase, TradeFeeSchema
from hummingbot.core.event.events import BuyOrderCreatedEvent, MarketEvent, MarketOrderFailureEvent
from hummingbot.model import HummingbotBase
from hummingbot.model.bot_run import BotRun
from hummingbot.model.order import Order
from hummingbot.model.order_status import OrderStatus
from hummingbot.model.position import Position
from hummingbot.model.trade_fill import TradeFill
from hummingbot.remote_iface.mqtt import MQTTMarketEventForwarder, MQTTStatusUpdates, mqtt_serialize
from test.stack_files.stand_in_exchange import StandInExchange

OWNER_FOLDER = Path(__file__).resolve().parents[2] / "scripts" / "owner"
if str(OWNER_FOLDER) not in sys.path:
    sys.path.insert(0, str(OWNER_FOLDER))

import bot_database  # noqa: E402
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


def fill_row(client_id, trade, received_ms=None, exchange_order_id=None):
    """What the recorder writes for a trade of the exchange. The connector makes the fee like this, and the recorder
    leaves out the one in the quote asset if it cannot convert it."""
    side, other_asset = TradeType[trade["side"].upper()], trade["alternateFeeAsset"]
    paid = TokenAmount(other_asset or "USDT", Decimal(trade["alternateFee"] if other_asset else trade["fee"]))
    fee = TradeFeeBase.new_spot_fee(
        fee_schema=TradeFeeSchema(), trade_type=side, percent_token=paid.token, flat_fees=[paid])
    return TradeFill(
        config_file_path="", strategy="", market="nonkyc", symbol="XMR-USDT", base_asset="XMR", quote_asset="USDT",
        timestamp=1, order_id=client_id, trade_type=side.name, order_type="LIMIT", price=Decimal(trade["price"]),
        amount=Decimal(trade["quantity"]), trade_fee=fee.to_json(),
        trade_fee_in_quote=None if other_asset else paid.amount, exchange_trade_id=trade["id"],
        exchange_order_id=exchange_order_id, received_timestamp_ms=received_ms)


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


def write_journal(path, *parts):
    """A journal as the ladder makes it. Each part is the second in which it begins, the second of its last booking or
    None, and the sums of its fills: coins, money and fees. The first one is the opening, the others are new start
    amounts."""
    journal = PurseLedger(
        path, controller_id=CONTROLLER_ID, controller_name="range_inventory_ladder", trading_pair="XMR-USDT")
    journal.create()
    opening = (
        "owned_quote", "owned_base", "seed_value_quote", "reference_price", "wallet_quote_total", "wallet_base_total",
        "unavailable_quote", "unavailable_base", "contributed_opening_quote", "earned_opening_quote")
    new_amounts = (
        "old_owned_quote", "old_owned_base", "old_seed_value_quote", "new_owned_quote", "new_owned_base",
        "new_seed_value_quote", "reference_price")
    for number, (begins, last_booking, coins, money, fees) in enumerate(parts or [(OPENED, OPENED, 0, 0, 0)]):
        epoch_id = journal.next_epoch_id()
        if number == 0:
            journal.append("opening_epoch", {
                **{name: "0" for name in opening}, "epoch_id": epoch_id, "predecessor": None, "note": None,
                "opening_basis_quality": "current_equity_only"}, ts=begins)
        else:
            journal.append("reseed_epoch", {
                **{name: "0" for name in new_amounts}, "epoch_id": epoch_id, "prev_epoch_id": None,
                "token": f"{number}:170"}, ts=begins)
        if last_booking is not None:
            journal.update_fills_rollup(
                epoch_id=epoch_id, d_base=Decimal(coins), d_quote=Decimal(money), d_fees=Decimal(fees), fills=1,
                ts=last_booking)
    journal.save()
    return path


def run_real_ladder(state, journal, quote=Decimal(0), base=Decimal(0), moments=(0,), orders=None, config=None,
                    has_price=True):
    """Run the cycles of a real ladder at these moments, in seconds, with copies of its files. Its wallet has `quote`
    USDT and `base` XMR more than its books, its connector has these open orders, and `config` changes its
    configuration. Returns the ladder, and what the bot sends about it after each cycle."""
    clock, reports = [0.0], []
    wallet = {"USDT": 100 + quote, "XMR": Decimal("0.2") + base}
    provider = MagicMock()
    provider.time.side_effect = lambda: clock[0]
    provider.get_price_by_type.side_effect = lambda _, __, kind: {
        PriceType.MidPrice: Decimal(300), PriceType.BestBid: Decimal(299), PriceType.BestAsk: Decimal(301),
    }[kind] if has_price else None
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
                RangeInventoryLadderConfig(**{
                    **LADDER_CONFIG, "state_file_name": "state.json", "diagnostic_log_enabled": False,
                    **(config or {})}),
                market_data_provider=provider, actions_queue=MagicMock())
            ladder._emit_structured = MagicMock()
            ladder.logger = MagicMock()  # so that a test can count what the ladder has logged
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
        self.assertEqual("(5, 1, 1, 0)", result.stdout.strip(), result.stderr)

    def test_postgresql_can_neither_write_nor_take_forever(self):
        with patch.dict(os.environ, {"DATABASE_URL": "postgresql+asyncpg://somebody@127.0.0.1:1/bots"}), \
                patch.object(bot_database, "create_engine") as create:
            bot_database._engine(None, 7)
        given = create.call_args.kwargs["connect_args"]
        self.assertEqual(7, given["connect_timeout"])
        self.assertEqual("-c default_transaction_read_only=on -c statement_timeout=7000", given["options"])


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


def progress(amount, price="400"):
    """What the state file has for an executor that has filled this amount. The fee is the one of the stand-in."""
    money = Decimal(amount) * Decimal(price)
    return {"base": str(amount), "quote": str(money), "fees": str(money * Decimal("0.002"))}


class TestCompareFills(ToolTest):
    """All times are seconds since OPENED. If a test says nothing else, an order buys at 400 USDT, and order number n
    was made in second n and has one trade then, of 0.01 XMR. The books, the journal and the database have every fill
    that a test does not take out."""

    def setUp(self):
        super().setUp()
        self.use_exchange()
        self.rows, self.booked = {}, {}
        self.journal_fills = []  # second, side, amount and price of what the ladder has booked in its journal

    def add_order(self, number, controller_id=CONTROLLER_ID, executor_id=None, client_id=None, amounts=("0.01",),
                  side="buy", price="400", seconds=None, created=None, received=None):
        """`seconds` are the times of the trades. The order was made at the first of them, or at `created`, and the bot
        got and booked the trades at the times `received`, or at once: these are the times of the bot, and its clock can
        differ from the one of the exchange."""
        client_id = client_id or f"HBOT-{number}"
        executor_id = executor_id or f"executor-{number}"
        seconds = seconds or [number] * len(amounts)
        created = seconds[0] if created is None else created
        received = received or [max(second, created) for second in seconds]
        order = self.exchange.add_order(client_id, side=side, quantity="1", price=price, is_active=False)
        for amount, second, booked in zip(amounts, seconds, received):
            self.exchange.add_trade(order, amount, (OPENED + second) * 1000)
            if controller_id == CONTROLLER_ID and client_id.startswith("HBOT-"):
                self.journal_fills.append((booked, side, Decimal(amount), Decimal(price)))
        self.rows[number] = [
            order_row(client_id, order["id"], controller_id, executor_id, created=(OPENED + created) * 1000),
            *(fill_row(client_id, trade, int((OPENED + second) * 1000), order["id"])
              for trade, second in zip(order["trades"], received))]
        old, new = self.booked.get(executor_id), progress(sum(Decimal(amount) for amount in amounts), price)
        self.booked[executor_id] = new if old is None else {
            name: str(Decimal(old[name]) + Decimal(new[name])) for name in new}
        return order

    def journal_part(self, begins, ends):
        """The part of the journal between these times, for write_journal. The fee is the one of the stand-in."""
        last_booking, coins, money, fees = None, Decimal(0), Decimal(0), Decimal(0)
        for second, side, amount, price in self.journal_fills:
            if begins <= second < ends:
                bought, fee = amount if side == "buy" else -amount, amount * price * Decimal("0.002")
                last_booking = max(last_booking or 0, OPENED + second)
                coins, money, fees = coins + bought, money - bought * price - fee, fees + fee
        return OPENED + begins, last_booking, coins, money, fees

    def compare(self, since=0, parts=((0, 1000),)):
        """Run the tool for the time after `since`, with a journal of these parts."""
        state = write_state(self.folder / "copy" / "ladder.json", booked_fill_progress=self.booked)
        journal = write_journal(
            self.folder / "copy" / "ladder.purse.json", *(self.journal_part(*part) for part in parts))
        database = self.database(*(row for rows in self.rows.values() for row in rows))
        before = {path: path.read_bytes() for path in (state, journal, database)}
        code, printed = self.run_tool(
            compare_fills, "--since", datetime.fromtimestamp(OPENED + since, timezone.utc).isoformat(), "--pair",
            "XMR-USDT", "--state", state, "--journal", journal, "--database", database)
        self.assertEqual(before, {path: path.read_bytes() for path in before})
        return code, printed.splitlines()

    def test_one_missing_and_one_different_fill_among_many_right_ones(self):
        for number in range(1, 41):
            self.add_order(number)
        # The books miss the last order and have half of number 5. The database misses number 9 and has half of 11.
        del self.booked["executor-40"]
        self.booked["executor-5"] = progress("0.005")
        self.journal_fills[4] = (5, "buy", Decimal("0.005"), Decimal(400))
        del self.journal_fills[39]
        self.rows[9] = self.rows[9][:1]
        self.rows[11][1].amount = Decimal("0.005")
        code, lines = self.compare()
        self.assertEqual(1, code)
        self.assertEqual([
            "trades of the pair since that time: 40", "orders of the ladder with such trades: 40",
            "orders of anybody else with such trades: 0",
            "books: right: 38", "books: amount that is right: 0.38",
            "books: missing: 1", "books: amount that is missing: 0.01",
            "books: different: 1", "books: amount that is different: 0.005",
            "books: not comparable: 0", "books: amount that is not comparable: 0",
            "books: difference in the quote asset: 2", "books: difference in the fees: 0.004",
            "books: orders that they only have as a sum with others: 0",
            "books: no longer listed: 0", "books: amount that is no longer listed: 0",
            "books: no longer listed, and the journal does not show that they were booked: 0",
            "database: right: 38", "database: amount that is right: 0.38",
            "database: missing: 1", "database: amount that is missing: 0.01",
            "database: different: 1", "database: amount that is different: 0.005",
            "database: not comparable: 0", "database: amount that is not comparable: 0",
            "database: trades that are missing, wrong or not known to the exchange: 2",
            "database: orders whose own row is missing, or is the one of another order, exchange or pair: 0",
            "journal: parts since that time: 1", "journal: parts that have all fills: 0",
            "journal: parts that differ: 1", "journal: parts that cannot be decided: 0",
            "journal: difference in the base asset: 0.015", "journal: difference in the quote asset: 6.012",
            "journal: difference in the fees: 0.012", "result: fail",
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
        code, lines = self.compare()
        self.assertEqual(0, code, lines)
        self.assertIn("trades of the pair since that time: 501", lines)
        self.assertIn("books: right: 501", lines)
        self.assertIn("database: right: 501", lines)
        self.assertIn("journal: parts that have all fills: 1", lines)
        # It reads one hour more, because the clocks can differ.
        pages = [query for _, path, query, _ in self.exchange.requests if path == "/account/trades"]
        self.assertEqual([f"limit=500&since={(OPENED - 3600) * 1000}&skip={skip}" for skip in (0, 500)], pages)

    def test_an_order_with_trades_from_before_the_time_is_asked_for_as_a_whole(self):
        order = self.add_order(1, amounts=("0.01", "0.02"), seconds=(5, 20))
        code, lines = self.compare(since=10)
        self.assertEqual(0, code, lines)
        self.assertIn("trades of the pair since that time: 1", lines)
        self.assertIn("books: right: 1", lines)
        self.assertIn("books: amount that is right: 0.03", lines)
        self.assertIn("database: right: 1", lines)
        paths = [path for _, path, _, _ in self.exchange.requests]
        self.assertEqual(1, paths.count(f"/getorderwithtrades/{order['id']}"))

    def test_a_missed_fill_is_not_hidden_by_an_older_one_of_the_same_size(self):
        # The books and the database have only the first fill. The answer of the exchange has only the second one.
        self.add_order(1, amounts=("0.01", "0.01"), seconds=(5, 20))
        self.rows[1].pop()
        self.booked["executor-1"] = progress("0.01")
        code, lines = self.compare(since=10)
        self.assertEqual(1, code, lines)
        for place in ("books", "database"):
            self.assertIn(f"{place}: different: 1", lines)
            self.assertIn(f"{place}: amount that is different: 0.01", lines)

    def test_a_missed_fill_is_not_hidden_by_clocks_that_differ(self):
        # The bot made the order in second 10. For the exchange its first fill was before that, and before --since.
        for reason, first, missed_in_the_database, books_differ in (
            ("nobody has the second one", 8, 2, True), ("the books do not have it", 8, None, True),
            ("the database does not have it", 8, 2, False), ("nobody has the first one", 8, 1, True),
            ("the clocks differ by more than an hour", -5000, 2, True),
            ("they do, and only the books do not have it", -5000, None, True),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                self.add_order(1, amounts=("0.01", "0.01"), seconds=(first, 20), created=10)
                if missed_in_the_database:
                    del self.rows[1][missed_in_the_database]
                if books_differ:
                    self.booked["executor-1"] = progress("0.01")
                code, lines = self.compare(since=10)
                self.assertEqual(1, code, lines)
                self.assertIn(f"books: different: {int(books_differ)}", lines)
                self.assertIn(f"database: different: {int(missed_in_the_database is not None)}", lines)

    def test_clocks_that_differ_do_not_make_a_difference(self):
        self.add_order(1, amounts=("0.01", "0.01"), seconds=(8, 20), created=10)
        self.add_order(2, seconds=(9,), created=11)  # its only fill
        code, lines = self.compare(since=10)
        self.assertEqual(0, code, lines)
        self.assertIn("trades of the pair since that time: 3", lines)
        self.assertIn("books: right: 2", lines)
        self.assertIn("database: right: 2", lines)

    def test_clocks_that_differ_do_not_hide_a_fill_that_the_journal_lacks(self):
        # The journal begins in second 10 and has the first fill of order 1, but not the second one.
        self.add_order(1, amounts=("0.01", "0.01"), seconds=(8, 20), created=10)
        self.add_order(2, seconds=(30,))
        del self.booked["executor-1"]
        self.journal_fills[:2] = [(10, "buy", Decimal("0.01"), Decimal(400))]
        code, lines = self.compare(since=10, parts=((10, 1000),))
        self.assertEqual(1, code, lines)
        self.assertIn("books: no longer listed, and the journal does not show that they were booked: 1", lines)
        self.assertIn("journal: difference in the base asset: 0.01", lines)

    def test_a_missed_fill_is_not_hidden_by_an_older_order_of_its_executor(self):
        # The second time the older order is one of the time after --since, if the clock of the bot is asked.
        for created in (5, 10):
            with self.subTest(created=created):
                self.setUp()
                self.add_order(1, executor_id="executor", seconds=(5,), created=created)
                self.add_order(2, executor_id="executor", seconds=(20,))
                self.booked["executor"] = progress("0.01")
                code, lines = self.compare(since=10)
                self.assertEqual(1, code, lines)
                orders = 1 if created < 10 else 2
                self.assertIn(f"orders of the ladder with such trades: {orders}", lines)
                self.assertIn(f"books: different: {orders}", lines)

    def test_an_order_of_the_executor_without_its_exchange_id_is_asked_for(self):
        # The answer to its creation was lost, so the list of trades cannot tell what it has filled.
        for exchange_id in (None, "UNKNOWN"):
            with self.subTest(exchange_id=exchange_id):
                self.setUp()
                self.add_order(1, executor_id="executor", seconds=(8,), created=10)
                self.add_order(2, executor_id="executor", seconds=(20,))
                self.rows[1][0].exchange_order_id = exchange_id
                self.booked["executor"] = progress("0.01")
                code, lines = self.compare(since=10)
                self.assertEqual(1, code, lines)
                self.assertIn("books: different: 1", lines)
                self.assertIn(
                    "/getorderwithtrades/HBOT-1", [path for _, path, _, _ in self.exchange.requests])

    def test_the_books_need_the_money_and_the_fees_as_well(self):
        # The journal begins before the time, so only the state file can show it.
        for name, line in (
            ("quote", "books: difference in the quote asset: 4"), ("fees", "books: difference in the fees: 0.008"),
        ):
            for booked in ("0", None):
                with self.subTest(name=name, booked=booked):
                    self.setUp()
                    self.add_order(1)
                    self.assertEqual(0, self.compare(since=1)[0])
                    self.setUp()
                    self.add_order(1)
                    del self.booked["executor-1"][name]
                    if booked:
                        self.booked["executor-1"][name] = booked
                    code, lines = self.compare(since=1)
                    self.assertEqual(1, code, lines)
                    self.assertIn("books: right: 0", lines)
                    self.assertIn("books: different: 1", lines)
                    self.assertIn("books: amount that is different: 0", lines)
                    self.assertIn(line, lines)
                    self.assertIn("database: right: 1", lines)

    def test_an_executor_with_two_orders_is_compared_as_one(self):
        # The orders are counted one by one all the same.
        for reason, since, orders in (("both are new", 0, 2), ("the first one is not in the answer", 10, 1)):
            with self.subTest(reason=reason):
                self.setUp()
                self.add_order(1, executor_id="executor", seconds=(5,))
                self.add_order(2, executor_id="executor", seconds=(20,))
                code, lines = self.compare(since=since)
                self.assertEqual(0, code, lines)
                self.assertIn(f"books: right: {orders}", lines)
                self.assertIn(f"books: amount that is right: 0.0{orders}", lines)
                self.assertIn(f"books: orders that they only have as a sum with others: {orders}", lines)
                self.assertIn(f"database: right: {orders}", lines)

    def test_an_order_that_the_books_have_dropped_is_decided_by_the_journal(self):
        # A fill that is not the last one can also have been booked, while another one was not. So it is not "missing".
        for reason, since, dropped, is_missed, code, missing, undecided, all_fills, differ, unknown in (
            ("the journal has everything", 0, 1, False, 0, 0, 0, 1, 0, 0),
            ("the journal lacks the last fill", 0, 3, True, 1, 1, 0, 0, 1, 0),
            ("the journal lacks an older fill", 0, 1, True, 1, 0, 1, 0, 1, 0),
            ("the time is after the opening of the journal", 1, 1, False, 1, 0, 1, 0, 0, 1),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                for number in (1, 2, 3):
                    self.add_order(number)
                del self.booked[f"executor-{dropped}"]
                if is_missed:
                    del self.journal_fills[dropped - 1]
                result, lines = self.compare(since=since)
                self.assertEqual(code, result, lines)
                self.assertIn(f"books: missing: {missing}", lines)
                self.assertIn(f"books: no longer listed: {1 - missing}", lines)
                self.assertIn(
                    f"books: no longer listed, and the journal does not show that they were booked: {undecided}",
                    lines)
                self.assertIn(f"journal: parts that have all fills: {all_fills}", lines)
                self.assertIn(f"journal: parts that differ: {differ}", lines)
                self.assertIn(f"journal: parts that cannot be decided: {unknown}", lines)
                # What was not compared is not known. It is not zero.
                difference = "unknown" if unknown else "0.01" if is_missed else "0"
                self.assertIn(f"journal: difference in the base asset: {difference}", lines)

    def test_each_part_of_the_journal_is_compared(self):
        # New start amounts empty the list of the books. So only the first part knows whether orders 5 and 6 were
        # booked, and it has only one sum: if it lacks one of the two, it does not say which one.
        for reason, are_there, missing, undecided in (
            ("everything was booked", ("0.01", "0.01"), 0, 0), ("both fills of the first part were missed", (), 2, 0),
            ("one of them was", (None, "0.01"), 0, 2),
            ("a half of one, which is no whole order", ("0.005", "0.01"), 0, 2),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                for number in (5, 6, 15):
                    self.add_order(number)
                del self.booked["executor-5"], self.booked["executor-6"]
                self.journal_fills[:2] = [
                    (second, "buy", Decimal(amount), Decimal(400))
                    for second, amount in zip((5, 6), are_there) if amount]
                code, lines = self.compare(parts=((0, 10), (10, 1000)))
                is_right = are_there == ("0.01", "0.01")
                self.assertEqual(0 if is_right else 1, code, lines)
                self.assertIn(f"books: missing: {missing}", lines)
                self.assertIn(f"books: no longer listed: {2 - missing}", lines)
                self.assertIn(
                    f"books: no longer listed, and the journal does not show that they were booked: {undecided}",
                    lines)
                self.assertIn("journal: parts since that time: 2", lines)
                self.assertIn(f"journal: parts that have all fills: {2 if is_right else 1}", lines)

    def test_the_clock_of_the_exchange_can_be_ahead_of_the_last_booking(self):
        # The ladder has booked each fill half a second before the time that the exchange gives it, and has dropped the
        # first two orders. The time alone would say that order 2 was never booked.
        for reason, booked, missing, amount, undecided in (
            ("everything was booked", (0, 1), 0, "0", 0), ("the first order was missed", (1,), 0, "0", 2),
            ("the second one was", (0,), 0, "0", 2), ("both were", (), 2, "0.04", 0),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                self.add_order(1, amounts=("0.03",), created=0, received=(0.5,))
                self.add_order(2, created=1, received=(1.5,))
                self.booked.clear()
                self.journal_fills = [self.journal_fills[number] for number in booked]
                code, lines = self.compare()
                self.assertEqual(0 if len(booked) == 2 else 1, code, lines)
                self.assertIn(f"books: missing: {missing}", lines)
                self.assertIn(f"books: amount that is missing: {amount}", lines)
                self.assertIn(f"books: no longer listed: {2 - missing}", lines)
                self.assertIn(
                    f"books: no longer listed, and the journal does not show that they were booked: {undecided}",
                    lines)

    def test_the_last_orders_can_be_missing_together(self):
        # The state file has order 2 and a half of order 1. The journal lacks the other half, and orders 3 and 4.
        for number in (1, 2, 3, 4):
            self.add_order(number, amounts=(f"0.0{number}",))
        del self.booked["executor-3"], self.booked["executor-4"], self.journal_fills[2:]
        self.booked["executor-1"] = progress("0.005")
        self.journal_fills[0] = (1, "buy", Decimal("0.005"), Decimal(400))
        code, lines = self.compare()
        self.assertEqual(1, code, lines)
        self.assertIn("books: right: 1", lines)
        self.assertIn("books: missing: 2", lines)
        self.assertIn("books: amount that is missing: 0.07", lines)
        self.assertIn("books: different: 1", lines)
        self.assertIn("books: amount that is different: 0.005", lines)
        self.assertIn("books: no longer listed: 0", lines)
        self.assertIn("books: no longer listed, and the journal does not show that they were booked: 0", lines)

    def test_a_sum_that_other_orders_can_have_as_well_names_none_as_missing(self):
        for reason, amounts, dropped, booked in (
            ("two later orders have the sum of the missed one", ("0.02", "0.01", "0.01"), (1, 2, 3), (2, 3)),
            ("two older ones have it", ("0.01", "0.01", "0.02"), (1, 2, 3), (1, 2)),
            ("the last two of four were missed", ("0.01", "0.02", "0.03", "0.04"), (1, 2, 3, 4), (1, 2)),
            # The ladder saves its state first. If it is killed then, the journal lacks an order that the state has.
            ("the journal lacks an older order of the state file", ("0.01", "0.01"), (2,), (2,)),
            ("the journal lacks a later order of the state file", ("0.01", "0.01"), (1,), (1,)),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                for number, amount in enumerate(amounts, 1):
                    self.add_order(number, amounts=(amount,))
                for number in dropped:
                    del self.booked[f"executor-{number}"]
                self.journal_fills = [self.journal_fills[number - 1] for number in booked]
                code, lines = self.compare()
                self.assertEqual(1, code, lines)
                self.assertIn("books: missing: 0", lines)
                self.assertIn("books: different: 0", lines)
                self.assertIn(f"books: no longer listed: {len(dropped)}", lines)
                self.assertIn(
                    f"books: no longer listed, and the journal does not show that they were booked: {len(dropped)}",
                    lines)
                self.assertIn("journal: parts that differ: 1", lines)

    def test_a_part_that_begins_before_the_time_can_still_show_that_it_lacks_a_fill(self):
        # The state file and the database are right each time. Order 1 is older than the time. If its fee is as large as
        # the one that the journal lacks, it has to be counted as well. One in another asset must not hide anything.
        coins = ("XMR", "0.000002")
        for reason, older, other_fee, booked, code, differ in (
            ("the journal has no booking", "0.001", None, (), 1, 1),
            ("its last booking is older than the last fill", "0.001", None, (0,), 1, 1),
            ("a later booking follows the missed one", "0.001", None, (0, 2), 1, 1),
            ("a later booking follows it, and the older fill is as large", "0.01", None, (0, 2), 1, 1),
            ("a later booking follows it, and the older fill has another fee", "0.001", coins, (0, 2), 1, 1),
            ("the older fill was missed", "0.01", None, (1, 2), 1, 1),
            ("everything was booked", "0.01", None, (0, 1, 2), 0, 0),
            ("everything was booked, and the older fill has another fee", "0.01", coins, (0, 1, 2), 0, 0),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                self.exchange.other_fee = other_fee
                self.add_order(1, amounts=(older,))
                self.exchange.other_fee = None
                self.add_order(10)
                self.add_order(20)
                self.journal_fills = [self.journal_fills[number] for number in booked]
                result, lines = self.compare(since=5)
                self.assertEqual(code, result, lines)
                self.assertIn("books: right: 2", lines)
                self.assertIn("database: right: 2", lines)
                self.assertIn(f"journal: parts that differ: {differ}", lines)
                self.assertIn(f"journal: parts that cannot be decided: {1 - differ}", lines)
                self.assertIn("journal: parts that have all fills: 0", lines)
                self.assertIn("journal: difference in the base asset: unknown", lines)

    def test_an_older_fill_only_counts_in_the_part_that_it_surely_belongs_to(self):
        # The second part begins in second 105, before the time. The clock of the exchange is ahead, so its time puts
        # the older fill into that part. The ladder had booked it in the first one, or not at all.
        for reason, second, received, is_stored, is_booked, differ in (
            ("the database knows when the bot got it", 110, 100, True, True, 0),
            ("nobody knows that", 110, 100, False, True, 0),
            ("nobody knows that, but it is too far away for the clocks", 5000, 5000, False, False, 1),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                self.add_order(1, seconds=(second,), created=90, received=(received,))
                self.add_order(2, seconds=(second + 100,))
                if not is_stored:
                    self.rows[1].pop()
                if not is_booked:
                    del self.journal_fills[0]
                code, lines = self.compare(since=second + 50, parts=((0, 105), (105, 10000)))
                self.assertEqual(differ, code, lines)
                self.assertIn("trades of the pair since that time: 1", lines)
                self.assertIn("books: right: 1", lines)
                self.assertIn("database: right: 1", lines)
                self.assertIn("journal: parts since that time: 1", lines)
                self.assertIn(f"journal: parts that differ: {differ}", lines)

    def test_a_fill_belongs_to_the_part_in_which_the_bot_got_it(self):
        # Order 1 was made in second 90, and there were new start amounts in second 105. So the books have dropped it.
        for reason, second, received, since, is_stored, code, undecided in (
            ("the clock of the exchange is ahead", 110, 100, 0, True, 0, 0),
            ("the clock of the exchange is behind", 100, 106, 0, True, 0, 0),
            ("nobody knows when the bot got it", 110, 100, 0, False, 1, 1),
            ("it belongs to the part that is not known as a whole", 110, 100, 103, True, 1, 1),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                self.add_order(1, seconds=(second,), created=90, received=(received,))
                self.booked.clear()
                if not is_stored:
                    self.rows[1].pop()
                result, lines = self.compare(since=since, parts=((0, 105), (105, 1000)))
                self.assertEqual(code, result, lines)
                self.assertIn("books: missing: 0", lines)
                self.assertIn("books: no longer listed: 1", lines)
                self.assertIn(
                    f"books: no longer listed, and the journal does not show that they were booked: {undecided}",
                    lines)
                self.assertIn(f"database: missing: {int(not is_stored)}", lines)

    def test_a_fill_that_nobody_has_is_missing_if_the_clocks_cannot_matter(self):
        # Only the exchange knows the time of order 2. An hour after the opening it cannot belong to an older part.
        for second, missing in ((2, 0), (5000, 1)):
            with self.subTest(second=second):
                self.setUp()
                self.add_order(1)
                self.add_order(2, seconds=(second,))
                self.rows[2].pop()
                del self.booked["executor-2"], self.journal_fills[1]
                code, lines = self.compare(parts=((0, 10000),))
                self.assertEqual(1, code, lines)
                self.assertIn(f"books: missing: {missing}", lines)
                self.assertIn(
                    f"books: no longer listed, and the journal does not show that they were booked: {1 - missing}",
                    lines)
                self.assertIn("database: missing: 1", lines)

    def test_a_missed_buy_and_a_missed_sale_of_the_same_size_do_not_pass(self):
        for reason, price in (("the money differs", "410"), ("only the fees differ", "400")):
            with self.subTest(reason=reason):
                self.setUp()
                self.add_order(1)
                self.add_order(2)
                self.add_order(3, side="sell", price=price)
                del self.booked["executor-2"], self.booked["executor-3"], self.journal_fills[1:]
                code, lines = self.compare()
                self.assertEqual(1, code, lines)
                self.assertIn("journal: difference in the base asset: 0", lines)
                self.assertIn("journal: parts that differ: 1", lines)
                self.assertIn("books: missing: 2", lines)
                self.assertIn("books: no longer listed: 0", lines)

    def test_a_fee_that_the_ladder_has_estimated_leaves_the_journal_undecided(self):
        # The coins are the same, but the money and the fees are not. No order that is missing explains that.
        self.add_order(1)
        self.booked.clear()
        self.journal_fills = []
        with patch.object(self, "journal_part", return_value=(OPENED, OPENED + 1, "0.01", "-4.01", "0.01")):
            code, lines = self.compare()
        self.assertEqual(1, code, lines)
        self.assertIn("books: missing: 0", lines)
        self.assertIn("books: no longer listed, and the journal does not show that they were booked: 1", lines)
        self.assertIn("journal: parts that differ: 1", lines)
        self.assertIn("journal: difference in the fees: 0.002", lines)

    def test_a_fee_in_another_asset_is_unknown_everywhere(self):
        # Nothing that has such a fee is right, and no difference in the fees is zero.
        for since in (0, 1):
            with self.subTest(since=since):
                self.setUp()
                self.add_order(1)
                self.exchange.other_fee = ("XMR", "0.0001")
                self.add_order(2)
                code, lines = self.compare(since=since)
                self.assertEqual(1, code, lines)
                for place in ("books", "database"):
                    self.assertIn(f"{place}: right: 1", lines)
                    self.assertIn(f"{place}: different: 0", lines)
                    self.assertIn(f"{place}: not comparable: 1", lines)
                    self.assertIn(f"{place}: amount that is not comparable: 0.01", lines)
                self.assertIn("books: difference in the quote asset: 0", lines)
                self.assertIn("books: difference in the fees: unknown", lines)
                self.assertIn("journal: difference in the fees: unknown", lines)
                self.assertIn("journal: parts that cannot be decided: 1", lines)

    def test_a_fee_in_another_asset_does_not_hide_a_difference(self):
        self.exchange.other_fee = ("XMR", "0.0001")
        self.add_order(1)
        self.booked["executor-1"] = progress("0.005")
        self.rows[1][1].price = Decimal(401)
        code, lines = self.compare()
        self.assertEqual(1, code, lines)
        for place in ("books", "database"):
            self.assertIn(f"{place}: different: 1", lines)
            self.assertIn(f"{place}: not comparable: 0", lines)

    def test_a_trade_that_does_not_say_what_fee_was_paid_is_no_pass(self):
        for changes in ({"alternateFeeAsset": "XMR"}, {"alternateFee": "0.0001"}):
            with self.subTest(changes=changes):
                self.setUp()
                self.add_order(1)
                self.exchange.trades[0].update(changes)
                code, lines = self.compare()
                self.assertEqual((2, ["fail: the exchange gave no answer that can be read"]), (code, lines))

    def test_many_trades_do_not_hide_a_small_fill_that_the_journal_lacks(self):
        self.add_order(1, amounts=("0.0001",))
        for number in range(2, 152):
            self.add_order(number)
        del self.booked["executor-1"], self.journal_fills[0]
        code, lines = self.compare()
        self.assertEqual(1, code, lines)
        self.assertIn("journal: parts that differ: 1", lines)
        self.assertIn("journal: difference in the base asset: 0.0001", lines)

    def test_many_trades_of_one_order_do_not_hide_one_that_the_database_lacks(self):
        self.add_order(1, amounts=("0.0001",) * 100)
        self.rows[1].pop()
        code, lines = self.compare()
        self.assertEqual(1, code, lines)
        self.assertIn("books: right: 1", lines)
        self.assertIn("journal: parts that have all fills: 1", lines)
        self.assertIn("database: different: 1", lines)
        self.assertIn("database: amount that is different: 0.0001", lines)

    def test_each_trade_in_the_database_has_to_be_the_one_of_the_exchange(self):
        def paid(amount="0.008", token="USDT", **changes):
            """The fee as it was paid, which the bot's own reports use. This one is right."""
            return {"trade_fee": {
                "fee_type": "DeductedFromReturns", "percent": "0", "percent_token": "USDT",
                "flat_fees": [{"token": token, "amount": amount}], **changes}}

        # The connector writes both, the second one for a fill that it finds again after a restart.
        for reason, changes in (("a flat fee", paid()), ("without the asset", paid(percent_token=None))):
            with self.subTest(reason=reason):
                self.setUp()
                self.add_order(1, side="sell")
                self.rows[1][1].trade_fee = changes["trade_fee"]
                self.assertEqual(0, self.compare()[0])
        # The books are right each time, and only the last two change the amount of the order.
        for reason, changes, is_doubled, wrong, apart in (
            ("another trade", {"exchange_trade_id": "another"}, False, 2, "0"),
            ("a sale as a buy", {"trade_type": "BUY"}, False, 1, "0"),
            ("another price", {"price": Decimal("400.01")}, False, 1, "0"),
            ("another fee", {"trade_fee_in_quote": Decimal("0.007999")}, False, 1, "0"),
            ("a fee that is not available", {"trade_fee_in_quote": None}, False, 1, "0"),
            ("another exchange", {"market": "kraken"}, False, 2, "0"),
            ("another pair", {"symbol": "DASH-USDT"}, False, 1, "0"),
            ("another base asset", {"base_asset": "DASH"}, False, 1, "0"),
            ("another quote asset", {"quote_asset": "BTC"}, False, 1, "0"),
            ("another fee as it was paid", paid("0.009"), False, 1, "0"),
            ("the fee in another asset", paid(token="XMR"), False, 1, "0"),
            ("the asset with a space", paid(token="USDT "), False, 1, "0"),
            ("a percentage on top of it", paid(percent="0.002"), False, 1, "0"),
            # It comes to the same fee. But the bot's report takes it off the money of the sale as well.
            ("a percentage instead of it", paid(percent="0.002", flat_fees=[]), False, 1, "0"),
            ("an empty percentage", paid(percent=""), False, 1, "0"),
            ("no percentage", paid(percent=None), False, 1, "0"),
            ("a percentage that is no number", paid(percent="sNaN"), False, 1, "0"),
            ("a type of fee that the bot does not know", paid(fee_type="another"), False, 1, "0"),
            ("no fee as it was paid", {"trade_fee": {}}, False, 1, "0"),
            ("a damaged fee", paid(flat_fees=[{"token": "USDT"}]), False, 1, "0"),
            ("another amount", {"amount": Decimal("0.0099")}, False, 1, "0.0001"),
            ("the same trade twice, with another id", {}, True, 1, "0.01"),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                order = self.add_order(1, side="sell")
                self.add_order(2)
                if is_doubled:
                    self.rows[1].append(fill_row("HBOT-1", {**order["trades"][0], "id": "another"}))
                for name, value in changes.items():
                    setattr(self.rows[1][1], name, value)
                code, lines = self.compare()
                self.assertEqual(1, code, lines)
                self.assertIn("books: right: 2", lines)
                self.assertIn("journal: parts that have all fills: 1", lines)
                self.assertIn("database: right: 1", lines)
                self.assertIn("database: different: 1", lines)
                self.assertIn(f"database: amount that is different: {apart}", lines)
                self.assertIn(
                    f"database: trades that are missing, wrong or not known to the exchange: {wrong}", lines)

    def test_the_database_has_to_have_the_right_order_with_its_trades(self):
        # The amounts are right each time. The bot does not always know the id that the exchange has given an order.
        for reason, order_changes, trade_changes, wrong_rows, wrong_trades in (
            ("everything is right", {}, {}, 0, 0),
            ("the answer to its creation was lost", {"exchange_order_id": "UNKNOWN"}, {"exchange_order_id": "UNKNOWN"},
             0, 0),
            ("an old row without the ids", {"exchange_order_id": None}, {"exchange_order_id": None}, 0, 0),
            ("the order has an id that nobody knows", {"exchange_order_id": "another"}, {}, 1, 0),
            ("the order has the id of order 2", {"exchange_order_id": 2}, {}, 1, 0),
            ("its trade has another id", {}, {"exchange_order_id": "another"}, 0, 1),
            ("another exchange", {"market": "kraken"}, {}, 1, 0),
            ("another pair", {"symbol": "DASH-USDT"}, {}, 1, 0),
            ("another base asset", {"base_asset": "DASH"}, {}, 1, 0),
            ("another quote asset", {"quote_asset": "BTC"}, {}, 1, 0),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                self.add_order(1)
                order_2 = self.add_order(2)
                for row, changes in zip(self.rows[1], (order_changes, trade_changes)):
                    for name, value in changes.items():
                        setattr(row, name, order_2["id"] if value == 2 else value)
                code, lines = self.compare()
                wrong = wrong_rows + wrong_trades
                self.assertEqual(wrong, code, lines)
                self.assertIn("books: right: 2", lines)
                self.assertIn("journal: parts that have all fills: 1", lines)
                self.assertIn(f"database: right: {2 - wrong}", lines)
                self.assertIn(f"database: different: {wrong}", lines)
                self.assertIn("database: amount that is different: 0", lines)
                self.assertIn(
                    f"database: trades that are missing, wrong or not known to the exchange: {wrong_trades}", lines)
                self.assertIn(
                    "database: orders whose own row is missing, or is the one of another order, exchange or pair: "
                    f"{wrong_rows}", lines)

    def test_what_the_database_cuts_off_is_not_missing(self):
        # It keeps six decimals of each trade, so it has 0.000003 of these.
        self.add_order(1, amounts=("0.0000019",) * 3)
        code, lines = self.compare()
        self.assertEqual(0, code, lines)
        self.assertIn("database: right: 1", lines)
        self.assertIn("database: amount that is right: 0.0000057", lines)

    def test_a_sale_counts_against_the_buys_in_the_journal(self):
        # The state file has the amount of a sale without a sign. The journal has the sum of buys less sales.
        for reason, is_missed in (("the journal has both", False), ("the journal lacks the sale", True)):
            with self.subTest(reason=reason):
                self.setUp()
                self.add_order(1, amounts=("0.03",))
                self.add_order(2, amounts=("0.01",), side="sell")
                if is_missed:
                    del self.journal_fills[1]
                code, lines = self.compare()
                self.assertEqual(1 if is_missed else 0, code, lines)
                self.assertIn("books: right: 2", lines)
                self.assertIn("database: right: 2", lines)
                self.assertIn(f"journal: parts that differ: {1 if is_missed else 0}", lines)

    def test_orders_of_anybody_else_are_left_out(self):
        self.add_order(1)
        self.add_order(2, controller_id="another_ladder_1")
        self.add_order(3, client_id="by hand")
        self.rows[3] = []
        code, lines = self.compare()
        self.assertEqual(0, code, lines)
        self.assertIn("orders of the ladder with such trades: 1", lines)
        self.assertIn("orders of anybody else with such trades: 2", lines)

    def test_an_order_of_the_bot_that_the_database_does_not_know(self):
        for reason, rows_that_are_gone, line in (
            ("it has nothing of it", 2, "database: missing: 1"), ("it has only its fill", 1, "database: different: 1"),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                self.add_order(1)
                del self.rows[1][:rows_that_are_gone]
                code, lines = self.compare()
                self.assertEqual(1, code, lines)
                self.assertIn(line, lines)
                self.assertIn(
                    "database: orders whose own row is missing, or is the one of another order, exchange or pair: 1",
                    lines)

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

    def test_a_journal_in_place_is_refused(self):
        # Its state file is a copy. The journal is in a folder below data, or next to the state file that is in use. The
        # configuration can give that one any name.
        for folder, state in (
            ("bot/data/ladder", None), ("elsewhere", "desk.json"), ("another", "desk.state"), ("a third", "desk"),
        ):
            with self.subTest(state=state):
                self.journal = self.folder / folder / "desk.purse.json"
                self.journal.parent.mkdir(parents=True)
                write_journal(self.journal)
                if state:
                    (self.journal.parent / "other.json.owner").write_bytes(b"{}")  # a ladder with other files
                    self.assertEqual(0, self.check()[0])
                    self.assertEqual(purse_path_for_state(self.journal.parent / state), self.journal)
                    (self.journal.parent / f"{state}.owner").write_bytes(b"{}")
                code, lines = self.check()
                self.assertEqual(2, code)
                self.assertIn("copy it to another folder", lines[0])

    def test_the_files_that_the_configuration_names_are_refused(self):
        # They were restored to another place than data, and the ladder has not saved its state there yet. So there is
        # no .owner file.
        state, journal = self.state, self.journal
        restored = write_state(self.folder / "restored" / "desk.state")
        its_journal = write_journal(purse_path_for_state(restored))
        self.assertEqual(0, self.check()[0])
        self.config.write_text(yaml.safe_dump({
            **LADDER_CONFIG, "allow_absolute_state_file_name": True, "state_file_name": str(restored)}),
            encoding="utf-8")
        for reason, given, code in (
            ("both are copies", (state, journal), 0), ("the state is in place", (restored, journal), 2),
            ("the journal is in place", (state, its_journal), 2),
        ):
            with self.subTest(reason=reason):
                self.state, self.journal = given
                result, lines = self.check()
                self.assertEqual(code, result, lines)
                self.assertEqual(code == 2, "copy it to another folder" in lines[0])

    def test_a_file_that_is_missing_is_named_without_its_name(self):
        for missing, message in ((self.copy / "none.json", "one of the files cannot be read"),
                                 (self.folder / "none" / "none.json", "the folder of one of the files cannot be read")):
            with self.subTest(message=message):
                self.state = missing
                self.assertEqual((2, [f"fail: {message}"]), self.check())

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

    def test_the_ladder_warns_about_a_surplus_when_the_tool_says(self):
        for quote, moments, warnings in (
            ("0.6", (0, 1799), 0), ("0.6", (0, 1800), 1), ("0.6", (0, 1800, 1801, 3600, 5400), 1),
            ("0.5", (0, 1800), 0),
        ):
            with self.subTest(quote=quote, moments=moments):
                _, lines = self.check("--quote-difference", quote)
                warns = quote == "0.6"
                self.assertEqual(warns, "wallet: it warns once in its log about a surplus: yes" in lines)
                self.assertEqual(warns, "wallet: it does so after this many seconds: 1800" in lines)
                ladder, _ = run_real_ladder(self.state, self.journal, Decimal(quote), moments=moments)
                logged = [call.args[0] for call in ladder.logger().warning.call_args_list]
                self.assertEqual(warnings, sum("possible ledger understatement" in text for text in logged), logged)

    def test_new_start_amounts_from_the_wallet_come_before_a_difference(self):
        # The wallet of the real ladder has 99.4 USDT. That is what it takes, if it is enough.
        asks = {"reseed_fund_from_wallet_once": True, "reseed_generation": 1}
        whole_journal = self.journal.read_bytes()
        for reason, done, config, is_journal_good, enough in (
            ("the configuration asks for them", None, asks, True, "85"),
            ("it asks for another amount than before", "1:170", {**asks, "reseed_fund_target_quote": 120}, True, "60"),
            ("just enough", None, {**asks, "reseed_fund_target_quote": "198.8"}, True, "99.4"),
            ("not enough", None, {**asks, "reseed_fund_target_quote": 199}, True, "99.5"),
            ("a smaller part is enough", None,
             {**asks, "reseed_fund_target_quote": 199, "reseed_min_claim_fraction": "0.4"}, True, "79.6"),
            ("the journal is damaged", None, asks, False, "85"),
            ("the ladder has them already", "1:170", asks, True, None),
            ("the configuration does not ask", None, {}, True, None),
        ):
            with self.subTest(reason=reason):
                write_state(self.state, last_reseed_token=done)
                self.journal.write_bytes(whole_journal if is_journal_good else whole_journal[:-20])
                self.config.write_text(yaml.safe_dump({**LADDER_CONFIG, **config}), encoding="utf-8")
                code, lines = self.check("--quote-difference", "-0.6")
                self.assertEqual(0 if is_journal_good else 1, code, lines)
                about_new_amounts = [] if enough is None else [
                    "wallet: the configuration asks for new start amounts that the ladder has not taken yet: yes",
                    "wallet: it takes them only if the wallet has at least this for them, in the quote asset: "
                    + enough,
                    f"wallet: it has to wait for its journal first: {'no' if is_journal_good else 'yes'}",
                    "wallet: the next lines only hold until it has taken them: yes"]
                self.assertEqual([
                    *about_new_amounts, "wallet: the ladder ignores this difference: no",
                    "wallet: it lowers its books to the wallet: yes",
                    "wallet: it does so after this many seconds: 120",
                    "wallet: the journal then has an undeclared outflow: no",
                    "wallet: it warns once in its log about a surplus: no",
                ], [line for line in lines if line.startswith("wallet: ")])

                takes_them = enough is not None and Decimal(enough) <= Decimal("99.4") and is_journal_good
                for seconds, books in ((119, "99.4" if takes_them else "100"), (120, "99.4")):
                    ladder, _ = run_real_ladder(
                        self.state, self.journal, Decimal("-0.6"), moments=(0, seconds), config=config)
                    self.assertEqual(Decimal(books), Decimal(ladder._state["owned_quote"]))
                    self.assertEqual(takes_them, ladder._state.get("last_reseed_token") not in (None, done))

    def test_new_start_amounts_are_named_without_a_difference_too(self):
        self.config.write_text(
            yaml.safe_dump({**LADDER_CONFIG, "reseed_fund_from_wallet_once": True}), encoding="utf-8")
        code, lines = self.check()
        self.assertEqual(0, code, lines)
        self.assertEqual(3, sum(line.startswith("wallet: ") for line in lines))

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

    def after_the_buy(self, action):
        """Call `action` once, before the exchange answers the first request that follows the buy."""
        waiting = [action]

        def look():
            if waiting and self.created():
                waiting.pop()()

        self.exchange.on_request = look

    def looks_at_the_buy(self):
        """How often the tool has asked for the buy. The first time is before it is sent."""
        paths = [path for _, path, _, _ in self.exchange.requests]
        return paths.count(f"/getorderwithtrades/{funded_test.CLIENT_IDS['buy']}")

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
        for body in self.exchange.bodies("/createorder"):
            self.assertEqual(("limit", "XMR/USDT"), (body["type"], body["symbol"]))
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
            spend_file.add(funded_test.PlannedOrder("buy", "XMR-USDT", Decimal("0.01"), Decimal(1)))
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
        buy = {"order": "buy", "pair": "XMR-USDT", "quantity": "0.005", "price": "400", "usd": "2"}
        self.spend_file.write_text(json.dumps({"version": 1, "orders": [buy]}), encoding="utf-8")
        self.assertEqual(0, self.run_test()[0])  # this one is right
        for content in (
            "", "{", "[]", "{}", json.dumps({"version": 2, "orders": []}), json.dumps({"version": 1, "orders": None}),
            *(json.dumps({"version": 1, "orders": [{**buy, **changes}]}) for changes in (
                {"usd": "NaN"}, {"quantity": "NaN"}, {"quantity": "Infinity", "usd": "Infinity"},
                {"quantity": "-0.005", "usd": "-2"}, {"quantity": "0.0126", "usd": "5.04"}, {"price": None},
                # One changed digit, and there would seem to be room for a larger sale.
                {"usd": "1"}, {"price": "100"}, {"quantity": "0.002"},
            )),
            json.dumps({"version": 1, "orders": [buy, buy]}),
        ):
            with self.subTest(content=content):
                self.spend_file.write_text(content, encoding="utf-8")
                code, printed = self.run_test("--live")
                self.assertEqual((2, "fail: the spend file is damaged, nothing was sent\n"), (code, printed))
                self.assertEqual([], self.exchange.requests)
                self.assertEqual(content, self.spend_file.read_text(encoding="utf-8"))

    def test_nothing_is_sold_if_the_exchange_has_another_buy_than_the_spend_file(self):
        order = self.exchange.add_order(funded_test.CLIENT_IDS["buy"], quantity="0.005", is_active=False)
        self.exchange.add_trade(order, "0.005", 1)
        self.spend_file.write_text(json.dumps({"version": 1, "orders": [
            {"order": "buy", "pair": "XMR-USDT", "quantity": "0.0025", "price": "400", "usd": "1"}]}), encoding="utf-8")
        code, printed = self.run_test("--live")
        self.assertEqual(2, code)
        self.assertIn("it is not known whether the order has ended", printed)
        self.assertEqual([], self.created())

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
        self.assertIn("buy: this tool asked for its cancellation: yes\n", printed)
        self.assertIn("buy: how it ended: cancelled or expired\n", printed)
        self.assertIn("sale: there is enough to sell: no", printed)
        self.assertEqual(1, len(self.created()))
        self.assertEqual([{"id": funded_test.CLIENT_IDS["buy"]}], self.exchange.bodies("/cancelorder"))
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

    def test_an_order_is_ended_if_the_answer_to_its_creation_is_no_refusal(self):
        def with_error(status, code):
            return lambda: self.exchange.refuse_next("/createorder", status, code, is_carried_out=True)

        for reason, prepare in (
            ("a server error with the code of a refusal", with_error(500, 20001)),
            ("a server error", with_error(503, 503)),
            ("a code that nobody has published", with_error(400, 7)),
            ("the order and a refusal at once",
             lambda: self.exchange.change_next_answer("/createorder", error={"code": 20001, "message": "no funds"})),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                self.exchange.fills_at_once = Decimal(0)
                prepare()
                result, printed = self.run_test("--live", fill_seconds=0)
                self.assertEqual(1, result, printed)
                self.assertIn("buy: this tool asked for its cancellation: yes", printed)
                self.assertEqual([False], [order["isActive"] for order in self.exchange.orders.values()])

    def test_only_a_refusal_says_that_an_order_was_not_created(self):
        for status, code, is_refusal in (
            (400, "20001", True), (403, "403", True), (429, "429", True), (200, "20001", True), (401, None, True),
            (500, "20001", False), (503, "503", False), (302, "400", False), (400, None, False), (400, "7", False),
        ):
            with self.subTest(status=status, code=code):
                error = nonkyc_account.RefusedError(status, code)
                self.assertEqual(is_refusal, error.says_order_was_not_created)
                self.assertFalse(
                    nonkyc_account.RefusedError(status, code, names_an_order=True).says_order_was_not_created)

    def test_an_answer_that_does_not_fit_the_order_is_not_used(self):
        for changes in (
            {"userProvidedId": "HBOT-1"}, {"market": {"id": "1", "symbol": "BTC/USDT"}}, {"side": "sell"},
            {"quantity": "0.0060"}, {"price": "401"}, {"price": None}, {"executedQuantity": "0.0060"},
            {"executedQuantity": "0.0040"}, {"trades": []}, {"executedQuantity": "0", "trades": []},
            {"isActive": True}, {"status": "Active"}, {"status": "Partly Filled"}, {"status": "a new one"},
            {"status": None},
        ):
            with self.subTest(changes=changes):
                self.setUp()
                self.after_the_buy(lambda: self.exchange.change_next_answer("/getorderwithtrades", **changes))
                code, printed = self.run_test("--live")
                self.assertEqual(0, code, printed)
                self.assertEqual([("buy", "0.0050", "400"), ("sell", "0.0050", "399")], self.created())
                self.assertEqual(3, self.looks_at_the_buy())  # it asked again
                self.assertEqual([], self.exchange.bodies("/cancelorder"))

    def test_an_open_order_that_is_called_inactive_is_cancelled(self):
        # Nothing else in the answer is wrong: the status is Active, and nothing has filled.
        for reason, is_once in (("one answer is wrong", True), ("every answer is wrong", False)):
            with self.subTest(reason=reason):
                self.setUp()
                self.exchange.fills_at_once = Decimal(0)

                def call_it_inactive():
                    if self.created():
                        self.exchange.change_next_answer("/getorderwithtrades", isActive=False)

                if is_once:
                    self.after_the_buy(call_it_inactive)
                else:
                    self.exchange.on_request = call_it_inactive
                code, printed = self.run_test("--live", fill_seconds=0)
                self.assertEqual(1, code, printed)
                self.assertIn("buy: how it ended: cancelled or expired\n", printed)
                self.assertEqual(["Cancelled"], [order["status"] for order in self.exchange.orders.values()])

    def test_answers_that_never_fit_sell_nothing(self):
        self.exchange.on_request = lambda: self.created() and self.exchange.change_next_answer(
            "/getorderwithtrades", executedQuantity="0.0060")
        with patch.object(funded_test, "END_SECONDS", 1):
            code, printed = self.run_test("--live", fill_seconds=0)
        self.assertEqual(2, code)
        self.assertIn("it is not known whether the order has ended", printed)
        self.assertEqual(["buy"], [side for side, _, _ in self.created()])
        self.assertEqual(funded_test.MOST_CANCELLATIONS, len(self.exchange.bodies("/cancelorder")))

    def test_an_order_that_the_exchange_does_not_show_is_cancelled_all_the_same(self):
        unavailable, unknown = (503, 503), (400, 20002)
        for reason, error, is_for_good, expected_code, expected_line in (
            ("the look fails for good", unavailable, True, 2, "fail: it is not known whether the order has ended."),
            ("it works again after a while", unavailable, False, 1, "buy: how it ended: cancelled or expired\n"),
            ("the order is unknown for good", unknown, True, 2, "fail: the exchange does not know the order."),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                self.exchange.fills_at_once = Decimal(0)

                def refuse_the_look():
                    if self.created() and (is_for_good or not self.exchange.bodies("/cancelorder")):
                        self.exchange.refuse_next("/getorderwithtrades", *error)

                self.exchange.on_request = refuse_the_look
                code, printed = self.run_test("--live", fill_seconds=0)
                self.assertEqual(expected_code, code, printed)
                self.assertIn(expected_line, printed)
                self.assertIn("buy: this tool asked for its cancellation: yes\n", printed)
                self.assertEqual(["Cancelled"], [order["status"] for order in self.exchange.orders.values()])
                # Once, because the exchange has confirmed it. It can block a key for many wrong requests.
                self.assertEqual([{"id": funded_test.CLIENT_IDS["buy"]}], self.exchange.bodies("/cancelorder"))
                self.assertGreater(self.looks_at_the_buy(), 2)

    def test_a_cancellation_is_repeated_only_if_it_can_be_of_use(self):
        # The exchange cannot show the order at all. After its end it refuses each cancellation. Only answers that are
        # about the order count: a confirmation, one that does not confirm it, and a refusal.
        exchange_path, most = "/cancelorder", funded_test.MOST_CANCELLATIONS
        for reason, part, prepare, times in (
            ("the order had filled before", 1, lambda: None, most),
            ("the answer was lost", 0, lambda: self.exchange.lose_next_answer(exchange_path), 1 + most),
            ("the answer does not confirm it", 0,
             lambda: self.exchange.change_next_answer(exchange_path, success=False), most),
            ("the exchange was not available", 0, lambda: self.exchange.refuse_next(exchange_path, 503, 503), 2),
            ("there were too many requests", 0, lambda: self.exchange.refuse_next(exchange_path, 429, 429), 2),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                self.exchange.fills_at_once = Decimal(part)
                prepare()
                self.exchange.on_request = lambda: self.created() and self.exchange.refuse_next(
                    "/getorderwithtrades", 503, 503)
                with patch.object(funded_test, "END_SECONDS", 1):  # time enough for many more
                    code, printed = self.run_test("--live", fill_seconds=0)
                self.assertEqual(2, code, printed)
                self.assertIn("it is not known whether the order has ended", printed)
                self.assertEqual(times, len(self.exchange.bodies(exchange_path)))
                self.assertFalse(any(order["isActive"] for order in self.exchange.orders.values()))

    def test_an_order_that_is_open_after_its_cancellation_is_cancelled_again(self):
        self.exchange.fills_at_once = Decimal(0)
        waiting = [True]

        def open_it_again():
            if waiting and self.exchange.bodies("/cancelorder"):
                waiting.pop()
                for order in self.exchange.orders.values():
                    order.update(isActive=True, status="Active")

        self.exchange.on_request = open_it_again
        code, printed = self.run_test("--live", fill_seconds=0)
        self.assertEqual(1, code, printed)
        self.assertIn("buy: how it ended: cancelled or expired\n", printed)
        self.assertEqual(2, len(self.exchange.bodies("/cancelorder")))

    def test_an_order_that_stays_open_is_not_cancelled_without_end(self):
        def show_an_old_answer():
            self.exchange.change_next_answer("/getorderwithtrades", isActive=True, status="Active")

        def open_it_again():
            for order in self.exchange.orders.values():
                order.update(isActive=True, status="Active")

        for reason, action in (
            ("the exchange has cancelled it and goes on showing it as open", show_an_old_answer),
            ("it is open again after each confirmed cancellation", open_it_again),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                self.exchange.fills_at_once = Decimal(0)
                self.exchange.on_request = lambda: self.exchange.bodies("/cancelorder") and action()
                with patch.object(funded_test, "END_SECONDS", 1):  # time enough for many more
                    code, printed = self.run_test("--live", fill_seconds=0)
                self.assertEqual(2, code, printed)
                self.assertIn("it is not known whether the order has ended", printed)
                self.assertEqual(funded_test.MOST_CANCELLATIONS, len(self.exchange.bodies("/cancelorder")))
                self.assertGreater(self.looks_at_the_buy(), 2 + funded_test.MOST_CANCELLATIONS)
                self.assertEqual(["buy"], [side for side, _, _ in self.created()])

    def test_an_answer_that_lacks_a_trade_that_was_seen_before_is_not_used(self):
        # The buy is open at the first look, with trades of 0.003 and 0.001. After its cancellation the exchange gives
        # another answer that does not contradict itself, but has only the first trade.
        for quantity in ("0.0030", "0.0040"):
            for is_once in (True, False):
                with self.subTest(quantity=quantity, is_once=is_once):
                    self.setUp()
                    self.exchange.fills_at_once = Decimal("0.6")
                    answers = []

                    def leave_the_second_trade_out():
                        for order in list(self.exchange.orders.values())[:1]:
                            if len(order["trades"]) == 1:
                                self.exchange.add_trade(order, "0.0010", 1)
                                self.exchange.fills_at_once = Decimal(1)  # for the sale
                            if self.exchange.bodies("/cancelorder") and not (is_once and answers):
                                answers.append({
                                    "executedQuantity": quantity,
                                    "trades": [{**order["trades"][0], "quantity": quantity}]})
                                self.exchange.change_next_answer("/getorderwithtrades", **answers[-1])

                    self.exchange.on_request = leave_the_second_trade_out
                    code, printed = self.run_test("--live", fill_seconds=0)
                    if is_once:  # it has asked again
                        self.assertEqual(1, code, printed)
                        self.assertEqual([("buy", "0.0050", "400"), ("sell", "0.0040", "399")], self.created())
                        self.assertEqual(4, self.looks_at_the_buy())
                    else:
                        self.assertEqual(2, code, printed)
                        self.assertIn("it is not known whether the order has ended", printed)
                        self.assertEqual(["buy"], [side for side, _, _ in self.created()])

    def test_a_trade_that_was_seen_with_other_terms_before_is_not_used(self):
        # The buy is open at the first look, with a trade of 0.004 that has cost coins. Then another 0.001 fills, for
        # money. The answer after that has both trades and does not contradict itself, but the first one has changed.
        for reason, changes in (
            ("it has cost fewer coins", {"alternateFee": "0.00002"}),
            ("it has cost another asset", {"alternateFeeAsset": "BTC"}),
            ("it has cost money", {"alternateFeeAsset": None, "alternateFee": None, "fee": "0.0032"}),
            ("its price is another one", {"price": "399"}),
        ):
            for is_once in (True, False):
                with self.subTest(reason=reason, is_once=is_once):
                    self.setUp()
                    self.exchange.fills_at_once, self.exchange.other_fee = Decimal("0.8"), ("XMR", "0.0002")
                    answers = []

                    def fill_the_rest_and_change_the_first_trade():
                        if not self.exchange.bodies("/cancelorder"):
                            return
                        order = next(iter(self.exchange.orders.values()))
                        if len(order["trades"]) == 1:
                            self.exchange.fills_at_once, self.exchange.other_fee = Decimal(1), None  # for the sale too
                            self.exchange.add_trade(order, "0.0010", 1)
                        if not (is_once and answers):
                            first, second = order["trades"]
                            answers.append([{**first, **changes}, second])
                            self.exchange.change_next_answer("/getorderwithtrades", trades=answers[-1])

                    self.exchange.on_request = fill_the_rest_and_change_the_first_trade
                    code, printed = self.run_test("--live", fill_seconds=0)
                    if is_once:  # it has asked again
                        self.assertEqual(0, code, printed)
                        self.assertEqual([("buy", "0.0050", "400"), ("sell", "0.0046", "399")], self.created())
                        self.assertIn("buy: fee that was paid in the base asset: 0.0002\n", printed)
                        self.assertEqual(4, self.looks_at_the_buy())
                    else:
                        self.assertEqual(2, code, printed)
                        self.assertIn("it is not known whether the order has ended", printed)
                        self.assertEqual(["buy"], [side for side, _, _ in self.created()])

    def test_a_wrong_fee_that_was_seen_first_only_costs_another_start(self):
        # The tool cannot tell which of the two answers was right. The next run only sees the right one.
        self.exchange.fills_at_once, self.exchange.other_fee = Decimal("0.8"), ("XMR", "0.0002")

        def change_the_fee():
            order = next(iter(self.exchange.orders.values()))
            self.exchange.change_next_answer(
                "/getorderwithtrades", trades=[{**order["trades"][0], "alternateFee": "0.00002"}])

        self.after_the_buy(change_the_fee)
        code, printed = self.run_test("--live", fill_seconds=0)
        self.assertEqual(2, code, printed)
        self.assertIn("it is not known whether the order has ended", printed)
        self.assertEqual(["Cancelled"], [order["status"] for order in self.exchange.orders.values()])
        self.exchange.fills_at_once = Decimal(1)
        code, printed = self.run_test("--live", fill_seconds=0)
        self.assertEqual(1, code, printed)  # the buy has not filled completely
        self.assertEqual([("buy", "0.0050", "400"), ("sell", "0.0036", "399")], self.created())
        self.assertIn("sale: filled completely: yes\n", printed)

    def test_an_order_that_the_exchange_does_not_show_has_its_time_before_it_is_cancelled(self):
        self.after_the_buy(lambda: self.exchange.refuse_next("/getorderwithtrades", 503, 503))
        code, printed = self.run_test("--live")
        self.assertEqual(0, code, printed)
        self.assertEqual([], self.exchange.bodies("/cancelorder"))

    def test_the_order_of_a_wrong_answer_is_not_cancelled(self):
        for reason, changes in (("only its id is wrong", {}), ("the client id as well", {"userProvidedId": "by hand"})):
            with self.subTest(reason=reason):
                self.setUp()
                self.exchange.fills_at_once = Decimal(0)
                other = self.exchange.add_order("by hand")
                self.after_the_buy(lambda: self.exchange.change_next_answer(
                    "/getorderwithtrades", id=other["id"], **changes))
                code, printed = self.run_test("--live", fill_seconds=0)
                self.assertEqual(1, code, printed)
                self.assertEqual([{"id": funded_test.CLIENT_IDS["buy"]}], self.exchange.bodies("/cancelorder"))
                self.assertEqual(
                    {"by hand": True, funded_test.CLIENT_IDS["buy"]: False},
                    {order["userProvidedId"]: order["isActive"] for order in self.exchange.orders.values()})

    def end_before_the_cancellation(self, status, part):
        """Each order is open at the first look. Then this part of it fills, and it ends with that status, before the
        cancellation arrives, which is the next request."""
        self.exchange.fills_at_once = Decimal(0)

        def end_after_a_look():
            if self.exchange.requests and self.exchange.requests[-1][1].startswith("/getorderwithtrades"):
                for order in self.exchange.orders.values():
                    if order["isActive"]:
                        if part:
                            self.exchange.add_trade(order, Decimal(order["quantity"]) * part, 1)
                        order.update(isActive=False, status=status)

        self.exchange.on_request = end_after_a_look

    def test_a_cancellation_that_came_too_late_is_not_reported_as_one(self):
        self.end_before_the_cancellation("Filled", Decimal(1))
        code, printed = self.run_test("--live", fill_seconds=0)
        self.assertEqual(0, code, printed)
        self.assertEqual(2, len(self.exchange.bodies("/cancelorder")))
        for name in ("buy", "sale"):
            self.assertIn(
                f"{name}: this tool asked for its cancellation: yes\n{name}: how it ended: filled\n"
                f"{name}: filled completely: yes\n", printed)

    def test_an_order_that_the_exchange_has_rejected_is_not_reported_as_cancelled(self):
        for part, orders in ((Decimal(0), 1), (Decimal("0.6"), 2)):
            with self.subTest(part=part):
                self.setUp()
                self.end_before_the_cancellation("Rejected", part)
                code, printed = self.run_test("--live", fill_seconds=0)
                self.assertEqual(1, code, printed)
                self.assertIn(
                    "buy: this tool asked for its cancellation: yes\nbuy: how it ended: rejected\n"
                    "buy: filled completely: no\n", printed)
                self.assertNotIn("cancelled", printed.partition("result:")[0].partition("buy: sent")[2])
                self.assertEqual(orders, len(self.created()))

    def test_a_pause_that_the_exchange_asks_for_is_kept(self):
        self.after_the_buy(lambda: self.exchange.refuse_next("/getorderwithtrades", 429, 429, retry_after="1"))
        code, printed = self.run_test("--live")
        self.assertEqual(0, code, printed)
        refused = [path for _, path, _, _ in self.exchange.requests].index("/createorder") + 1
        self.assertEqual(3, self.looks_at_the_buy())
        self.assertGreater(self.exchange.moments[refused + 1] - self.exchange.moments[refused], 0.9)

    def test_the_cancellation_keeps_a_pause_as_well(self):
        self.exchange.fills_at_once = Decimal(0)
        self.after_the_buy(lambda: self.exchange.refuse_next("/getorderwithtrades", 429, 429, retry_after="1"))
        with patch.object(funded_test, "END_SECONDS", 20):
            code, printed = self.run_test("--live", fill_seconds=0)
        self.assertEqual(1, code, printed)
        paths = [path for _, path, _, _ in self.exchange.requests]
        refused = paths.index("/createorder") + 1
        self.assertEqual("/cancelorder", paths[refused + 1])
        self.assertGreater(self.exchange.moments[refused + 1] - self.exchange.moments[refused], 0.9)

    def test_a_pause_that_is_too_long_ends_the_tool_without_another_request(self):
        self.after_the_buy(lambda: self.exchange.refuse_next("/getorderwithtrades", 429, 429, retry_after="3600"))
        code, printed = self.run_test("--live")
        self.assertEqual(2, code)
        self.assertIn("the exchange asks for a long pause. The order can still be open", printed)
        self.assertTrue(self.exchange.requests[-2][1] == "/createorder", self.exchange.requests[-2][1])

    def test_a_fee_in_another_asset_is_unknown_and_what_it_took_is_not_sold(self):
        # The sale pays the same fee again. So the coins of two fees are kept, and the account has none less at the end.
        for asset, in_base, sold in (("XMR", "0.0002", "0.0046"), ("BTC", "0", "0.0050")):
            with self.subTest(asset=asset):
                self.setUp()
                self.exchange.other_fee = (asset, "0.0002")
                code, printed = self.run_test("--live")
                self.assertEqual(0, code, printed)
                self.assertEqual([("buy", "0.0050", "400"), ("sell", sold, "399")], self.created())
                self.assertIn("buy: fee: unknown\n", printed)
                self.assertIn(f"buy: fee that was paid in the base asset: {in_base}\n", printed)
                self.assertIn("sale: coins that it took from what the account had before the test: 0\n", printed)

    def test_a_buy_that_does_not_say_what_fee_was_paid_is_not_sold(self):
        coins, money = ("XMR", "0.0002"), None
        for other_fee, field, value in (
            (coins, "alternateFeeAsset", None), (coins, "alternateFeeAsset", ""), (coins, "alternateFeeAsset", "gone"),
            (coins, "alternateFeeAsset", " "), (coins, "alternateFeeAsset", 7), (coins, "alternateFeeAsset", True),
            (coins, "alternateFee", None), (coins, "alternateFee", "0"), (coins, "alternateFee", "gone"),
            (money, "alternateFee", "gone"), (money, "fee", None), (money, "fee", "gone"), (money, "price", None),
        ):
            for is_once in (True, False):
                with self.subTest(field=field, value=value, is_paid_in_coins=other_fee is coins, is_once=is_once):
                    self.setUp()
                    self.exchange.other_fee = other_fee

                    def damage_the_trade():
                        for order in self.exchange.orders.values() if self.created() else ():
                            trade = {**order["trades"][0], field: value}
                            if value == "gone":
                                del trade[field]
                            self.exchange.change_next_answer("/getorderwithtrades", trades=[trade])

                    if is_once:
                        self.after_the_buy(damage_the_trade)
                    else:
                        self.exchange.on_request = damage_the_trade
                    code, printed = self.run_test("--live", fill_seconds=120 if is_once else 0)
                    if is_once:  # it has asked again
                        self.assertEqual(0, code, printed)
                        self.assertEqual("0.0046" if other_fee else "0.0050", self.created()[1][1])
                        self.assertEqual(3, self.looks_at_the_buy())
                    else:
                        self.assertEqual(2, code, printed)
                        self.assertIn("it is not known whether the order has ended", printed)
                        self.assertEqual(["buy"], [side for side, _, _ in self.created()])

    def test_a_sale_that_costs_coins_of_the_account_does_not_pass(self):
        self.after_the_buy(lambda: setattr(self.exchange, "other_fee", ("XMR", "0.0002")))
        code, printed = self.run_test("--live")
        self.assertEqual(1, code, printed)
        self.assertEqual([("buy", "0.0050", "400"), ("sell", "0.0050", "399")], self.created())
        self.assertIn("buy: fee: 0.004\n", printed)
        self.assertIn("sale: filled completely: yes\n", printed)
        self.assertIn("sale: coins that it took from what the account had before the test: 0.0002\n", printed)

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
        "unowned_connector_orders": {"count": 0}, "session_elapsed_s": "50", "market_data_ready": "True",
        "initialization_ready": "True", "purse": {"purse_ready": True, "reanchor_count": 3}, **changes}}


NOT_READY = {
    "market_data_ready": "False", "initialization_ready": "False", "reference_price": "0", "session_elapsed_s": "0"}


def event_of_the_bot(kind, event):
    """The topic and the message with which the bot itself reports an event of one of its orders."""
    sent = []
    forwarder = MQTTMarketEventForwarder(
        SimpleNamespace(ev_loop=None, markets={}, instance_id="bot-1"),
        SimpleNamespace(namespace="hbot", publish=lambda topic, payload, qos: sent.append((topic, payload))))
    forwarder._send_mqtt_event(kind.value, None, event)
    [(topic, payload)] = sent
    return topic, json.loads(mqtt_serialize(payload))


def failed_order(reason):
    return event_of_the_bot(MarketEvent.OrderFailure, MarketOrderFailureEvent(
        1.0, "HBOT-1", OrderType.LIMIT, error_message=reason, error_type="OSError"))


def created_order(milliseconds):
    seconds = milliseconds / 1000
    return event_of_the_bot(MarketEvent.BuyOrderCreated, BuyOrderCreatedEvent(
        seconds, OrderType.LIMIT, "XMR-USDT", Decimal("0.01"), Decimal(300), "HBOT-1", seconds))


def bot_is_online(in_seconds=0):
    """The topic and the message that the bot itself sends each time that it has connected to the message broker. It has
    the time of the connection, which is now or in so many seconds."""
    sent = []
    gateway = SimpleNamespace(namespace="hbot", publish=lambda topic, payload, qos: sent.append((topic, payload)))
    MQTTStatusUpdates(SimpleNamespace(ev_loop=None, instance_id="bot-1"), gateway).add_msg_to_queue(
        "online", msg_type="availability")
    [(topic, payload)] = sent
    payload["timestamp"] += in_seconds * 1000
    return topic, json.loads(mqtt_serialize(payload))


class StandInBroker:
    """Hands out messages when `may_begin` says so, calls `later` after a while and then stays silent. The first
    `losses` connections are lost after the messages. It has no way to publish, so a tool that tries to send a message
    fails."""

    def __init__(self, messages, later=None, may_begin=lambda: True, losses=0):
        self.topics = []
        self._messages = messages
        self._later = later
        self._may_begin = may_begin
        self._losses = losses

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
        while not self._may_begin():
            await asyncio.sleep(0.01)
        for topic, message in self._messages:
            yield SimpleNamespace(topic=topic, payload=json.dumps(message).encode())
        if self._losses:
            self._losses -= 1
            raise watch_first_cycles.aiomqtt.MqttError("the connection to 203.0.113.7 is lost")
        if self._later:
            await asyncio.sleep(0.3)
            self._later()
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

    def order_fails(self, reason):
        self.rules.receive("events", json.dumps(failed_order(reason)[1]), self.now)

    def changes(self):
        """What was printed, without the times."""
        return [line.split(":")[0] for line in self.output.getvalue().splitlines()]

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
            ("an order without an owner", lambda: self.rules.database((1, 1, 2, 0))),
            ("a rejected order", lambda: self.rules.database((1, 1, 0, 1))),
            ("a rejected order", lambda: self.order_fails("The exchange has rejected the order")),
            ("a rejected order", lambda: self.order_fails(None)),
            ("a balance that does not add up", too_little_in_the_wallet),
            ("a balance that does not add up", lambda: self.report(accounting_degraded="True")),
            ("a balance that does not add up", lambda: self.report(state_recovery_reason="corrupt_state")),
            ("a balance that does not add up",
             lambda: self.report(purse={"purse_ready": True, "reanchor_count": 4})),
            ("an error that repeats", the_same_error),
            ("a restart", a_new_run),
            ("a restart", lambda: self.rules.database((2, 1, 0, 0))),  # the bot had begun before the watch
            ("a restart", lambda: self.rules.database((1, 2, 0, 0))),  # the first run ended before its first report
        ):
            with self.subTest(rule=rule):
                self.setUp()
                self.report()
                self.rules.database((1, 1, 0, 0))
                self.assertEqual([], self.stops())
                trigger()
                self.assertEqual([rule], self.stops())
                # Everything is well again, and then it happens once more. The rule stays and is not printed again.
                self.report()
                self.rules.database((2 if rule == "a restart" else 1, 1, 0, 0))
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
        self.report(**NOT_READY)  # the ladder has no price
        self.report()
        created = {"timestamp": 1, "type": "BuyOrderCreated", "data": {"order_id": "HBOT-1"}}
        self.rules.receive("events", json.dumps(created), self.now)
        self.rules.receive("performance", json.dumps({CONTROLLER_ID: {}}), self.now)  # the end of the bot
        for text in ("one error", "one error", "another error", "a third error"):
            self.log(text)
        for _ in range(5):
            self.log("the same warning", level="WARNING")
        self.rules.database((None, 0, 0, 0))
        self.rules.database((None, 0, 0, 0))
        self.assertEqual(([], []), (self.rules.fired, self.stops()))
        self.assertEqual(0, self.rules.unreadable)

    def test_an_order_that_the_connector_holds_back_is_not_rejected(self):
        # After a lost connection the connector does not send an order for a moment. Its own words are used here.
        for reason, changes in (
            ("the server has disconnected", {"_last_server_disconnect_time": time.time()}),
            ("the balances are not known yet", {"_balance_settling": True}),
            ("a balance is missing", {"_balance_settling": True, "_balance_snapshot_incomplete": True}),
        ):
            with self.subTest(reason=reason):
                connector = MagicMock(**{
                    "_last_server_disconnect_time": 0, "_SERVER_DISCONNECT_BACKOFF": 10, "_balance_settling": False,
                    "_balance_settle_start": time.time(), "_BALANCE_SETTLE_TIMEOUT": 15,
                    "_balance_snapshot_incomplete": False, "_missing_nonzero_balance_assets": set(), **changes})
                with self.assertRaises(Exception) as held_back:
                    asyncio.run(NonkycExchange._place_order_and_process_update(connector, MagicMock()))
                self.order_fails(str(held_back.exception))
                self.assertEqual(([], 0), (self.rules.fired, self.rules.unreadable))

    def test_a_ladder_that_should_be_stopped_goes_on(self):
        for reason, cycles, goes_on in (
            ("it stands still", ((0, "1"), (61, "1"), (200, "1")), False),
            ("it is stopped after its first cycles", ((0, "1"), (5, "3"), (60, "8"), (61, "8"), (200, "8")), False),
            ("it is never stopped", ((0, "1"), (30, "31"), (61, "62"), (200, "201")), True),
            ("it begins again later", ((0, "1"), (61, "1"), (200, "2")), True),
            ("it begins only later", ((0, None), (61, None), (200, "2")), True),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                self.rules = watch_first_cycles.StopRules(0, ["stopped_1"])
                for now, elapsed in cycles:
                    report = {} if elapsed is None else ladder_report("SUN-USDT", session_elapsed_s=elapsed)
                    self.rules.receive("performance", json.dumps({"stopped_1": report}), now)
                self.assertEqual((goes_on, 0, 0), (
                    self.rules.has_a_stopped_one_that_runs, self.rules.unreadable, self.rules.ladders))
                self.assertEqual(int(goes_on), self.changes().count("a ladder that should be stopped goes on"))
                self.assertEqual({"stopped_1"}, self.rules.stopped_seen)

    def test_reports_that_stay_away_are_named_once(self):
        self.report()
        for now in (30, 61, 70, 200):
            self.rules.look_for_silence(now)
        self.report(300)
        self.assertEqual(["first report", "the reports stay away", "the reports are back"], self.changes())
        self.assertTrue(self.rules.was_silent)

    def test_a_minute_without_reports_or_cycles_counts_although_nobody_has_looked(self):
        # The tool can be waiting for the database in that moment. Then the next report is the first to tell.
        for reason, repeats, seconds, changes in (
            ("no reports for a minute", 0, 60, ["the reports stay away", "the reports are back"]),
            ("almost a minute", 0, 59, []),
            ("the same cycle for a minute", 59, 1,
             ["a ladder is not ready, or stands still", "a ladder is ready again"]),
            ("almost a minute of it", 58, 1, []),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                self.report()
                for _ in range(repeats):
                    self.report(session_elapsed_s="51")  # the other ladder goes on
                self.report(seconds)
                self.assertEqual(["first report", *changes], self.changes())
                self.assertEqual(
                    (bool(changes) and not repeats, bool(changes) and bool(repeats)),
                    (self.rules.was_silent, self.rules.was_a_ladder_idle))

    def test_the_end_does_not_wait_for_a_whole_minute_of_silence(self):
        # Nobody would notice a connection that is lost, or a ladder that stops, shortly before the end.
        last = watch_first_cycles.LAST_SECONDS
        for reason, is_report_repeated, seconds, is_noticed in (
            ("the reports go on", False, last - 1, False), ("the reports have stopped", False, last, True),
            ("the last cycle is repeated", True, last, True),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                self.report()
                end = self.now + seconds
                if is_report_repeated:
                    self.report(seconds, session_elapsed_s=str(50 + self.now))
                self.rules.look_for_silence(end)
                self.assertEqual(["first report"], self.changes())  # it is no minute yet
                self.rules.look_for_silence(end, last)
                self.assertEqual(is_noticed, self.rules.was_silent or self.rules.was_a_ladder_idle)

    def test_a_bot_that_still_starts_was_not_silent(self):
        self.rules.look_for_silence(61)
        self.report(100)
        self.rules.look_for_silence(101)
        self.assertEqual(["the reports stay away", "first report"], self.changes())
        self.assertFalse(self.rules.was_silent)

    def test_a_ladder_that_is_not_ready_is_named_once(self):
        self.report()
        for _ in range(4):
            self.report(30, **NOT_READY)
            self.rules.look_for_silence(self.now)
        self.assertEqual((2, 1), (self.rules.ladders, self.rules.ladders_not_ready))
        self.report()
        self.rules.look_for_silence(self.now)
        self.assertEqual(
            ["first report", "a ladder is not ready, or stands still", "a ladder is ready again"], self.changes())
        self.assertEqual((2, 0), (self.rules.ladders, self.rules.ladders_not_ready))
        self.assertTrue(self.rules.was_a_ladder_idle)

    def test_a_real_ladder_without_a_price_is_not_ready(self):
        moments = (0, 30, 61, 90)
        _, reports = run_real_ladder(
            write_state(self.folder / "ladder.json"), write_journal(self.folder / "ladder.purse.json"),
            moments=moments, has_price=False)
        for moment, report in zip(moments, reports):
            self.rules.receive("performance", report, moment)
            self.rules.look_for_silence(moment)
        self.assertEqual(
            (0, 1, 1), (self.rules.unreadable, self.rules.ladders, self.rules.ladders_not_ready))
        self.assertEqual(["first report", "a ladder is not ready, or stands still"], self.changes())
        self.assertFalse(self.rules.was_a_ladder_idle)  # it never was ready, so the bot can still be starting

    def test_a_real_ladder_that_stands_still_is_not_watched(self):
        # Without a connection to the exchange no ladder does another cycle. The bot goes on reporting the last one.
        for moments in ((0,), (0, 30)):  # in its first cycle the ladder has been running for 0 seconds
            with self.subTest(moments=moments):
                self.setUp()
                _, reports = run_real_ladder(
                    write_state(self.folder / "ladder.json"), write_journal(self.folder / "ladder.purse.json"),
                    moments=(*moments, moments[-1] + 100))
                last = moments[-1]
                for moment, report in (
                    *zip(moments, reports), *((last + seconds, reports[-2]) for seconds in (1, 30, 59)),
                ):
                    message = json.loads(report)
                    message[CONTROLLER_ID]["custom_info"]["timestamp_ms"] += moment  # it always has the time of now
                    self.rules.receive("performance", json.dumps(message), moment)
                    self.rules.look_for_silence(moment)
                self.assertEqual(["first report"], self.changes())
                self.rules.receive("performance", reports[-2], last + 60)
                self.rules.look_for_silence(last + 60)
                self.assertTrue(self.rules.was_a_ladder_idle)
                self.rules.receive("performance", reports[-1], last + 100)
                self.rules.look_for_silence(last + 100)
                self.assertEqual(
                    ["first report", "a ladder is not ready, or stands still", "a ladder is ready again"],
                    self.changes())
                self.assertEqual(([], 0), (self.rules.fired, self.rules.unreadable))
                self.assertTrue(self.rules.was_a_ladder_idle)

    def test_what_a_ladder_that_stands_still_says_about_the_wallet_is_old(self):
        # Since then the other ladder has sold coins, so the wallet has more. The two do not miss anything.
        def report(now, wallet, own):
            self.rules.receive("performance", json.dumps({
                "another_ladder_1": ladder_report(
                    "SUN-USDT", total_quote_balance=wallet, managed_quote_total=own, session_elapsed_s=str(now + 1)),
                CONTROLLER_ID: ladder_report()}), now)
            self.rules.look_for_silence(now)

        report(0, "210", "100")
        for now in range(10, 400, 10):
            report(now, "260", "150")
        self.assertEqual(([], []), (self.rules.fired, self.stops()))
        self.assertTrue(self.rules.was_a_ladder_idle)

    def test_a_lost_connection_is_named_once(self):
        for is_there in (True, False, False, True, True):
            self.rules.connection(is_there)
        self.assertEqual(
            ["listening, the bot can be started now", "no connection to the message broker, events can be missing",
             "connected to the message broker again"], self.changes())
        self.assertTrue(self.rules.was_disconnected)

    def test_a_time_without_a_price_does_not_hide_missing_coins(self):
        # The money is only missing for both ladders together. The one that stays ready does not miss any.
        for wallet in ({"total_base_balance": "0.1"}, {"total_quote_balance": "198.9"}):
            with self.subTest(wallet=wallet):
                self.setUp()
                self.report(**wallet)
                self.report(75, **NOT_READY, **wallet)
                self.assertEqual([], self.stops())
                self.report(75, **wallet)
                self.assertEqual(["a balance that does not add up"], self.stops())

    def test_a_ladder_that_is_not_ready_does_not_hide_what_the_others_miss(self):
        # Two ladders own 100 USDT each and the wallet has less. The third one begins later, or never.
        for reason, third, begins in (
            ("it has no price for a while", ladder_report("DASH-USDT", **NOT_READY), 40),
            ("it has no price at all", ladder_report("DASH-USDT", **NOT_READY), 1000),
            ("it never finishes a cycle", {"performance": {}, "custom_info": {}}, 1000),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                for now in range(0, 151, 10):
                    self.assertEqual([], self.stops())
                    new = {"total_quote_balance": "198.9", "session_elapsed_s": str(now + 1)}
                    self.rules.receive("performance", json.dumps({
                        "a_third_ladder_1":
                            ladder_report("DASH-USDT", managed_quote_total="0", **new) if now >= begins else third,
                        CONTROLLER_ID: ladder_report(**new), "another_ladder_1": ladder_report("SUN-USDT", **new),
                    }), now)
                self.assertEqual(["a balance that does not add up"], self.stops())
                self.assertEqual((0, 16), (self.rules.unreadable, self.rules.reports))

    def test_a_shortage_that_is_over_does_not_count_later(self):
        # The third ladder is never ready, so it has no part in it.
        def report(now, wallet):
            new = {"total_quote_balance": wallet, "session_elapsed_s": str(now + 1)}
            self.rules.receive("performance", json.dumps({
                "a_third_ladder_1": ladder_report("DASH-USDT", **NOT_READY),
                CONTROLLER_ID: ladder_report(**new), "another_ladder_1": ladder_report("SUN-USDT", **new)}), now)

        for now, wallet in ((0, "100"), (10, "210"), (200, "100"), (349, "100")):
            report(now, wallet)
        self.assertEqual([], self.stops())
        report(350, "100")
        self.assertEqual(["a balance that does not add up"], self.stops())

    def test_before_the_first_report_only_the_number_of_runs_counts(self):
        # What is wrong in the database can still belong to the run before this bot.
        self.rules.database(None, has_reported=False)
        self.rules.database((1, 0, 5, 5), has_reported=False)
        self.rules.database((2, 1, 5, 5), has_reported=False)
        self.assertEqual(([], False), (self.rules.fired, self.rules.database_failed))
        self.report()
        self.rules.database((2, 1, 0, 0))
        self.assertEqual([], self.rules.fired)
        self.rules.database(None)
        self.assertTrue(self.rules.database_failed)
        self.setUp()
        self.rules.database((3, 2, 5, 5), has_reported=False)
        self.assertEqual(["a restart"], self.stops())

    def test_a_message_that_cannot_be_read_is_counted(self):
        self.rules.receive("performance", b"{", 1)
        self.rules.receive("performance", json.dumps({CONTROLLER_ID: ladder_report(session_elapsed_s="x")}), 1)
        self.rules.receive("log", b"[]", 1)
        self.rules.receive("events", b"{}", 1)
        self.rules.receive("status_updates", b"{}", 1)
        self.assertEqual(5, self.rules.unreadable)


class TestWatchFirstCycles(ToolTest):
    def setUp(self):
        super().setUp()
        self.begins = int(time.time() * 1000) + 60_000  # a run that begins after the tool listens, whenever that is

    def watch(self, messages, database, later=None, database_seconds=0.05, events=None, ladders=1, stopped=(),
              **broker_options):
        """Watch for 0.6 seconds. If a test does not name the `events`, the run that begins at `begins` has created an
        order."""
        events = [created_order(self.begins)] if events is None else events
        broker = StandInBroker([*messages, *events], later, **broker_options)
        with patch.object(watch_first_cycles.aiomqtt, "Client", broker), \
                patch.object(watch_first_cycles, "_minutes", lambda _: 0.01), \
                patch.object(watch_first_cycles, "TICK_SECONDS", 0.02), \
                patch.object(watch_first_cycles, "RECONNECT_SECONDS", 0.05), \
                patch.object(watch_first_cycles, "DATABASE_SECONDS", database_seconds):
            code, printed = self.run_tool(
                watch_first_cycles, "--bot", "bot-1", "--ladders", str(ladders), "--minutes", "1", "--database", database,
                *(part for ladder in stopped for part in ("--stopped", ladder)))
        return code, printed.splitlines(), broker

    def test_a_healthy_start(self):
        # What happened in the run before does not count.
        database = self.database(
            BotRun(id="old", started_ts_ms=1000), BotRun(id="new", started_ts_ms=self.begins),
            order_row("HBOT-1", created=2000, controller_id=None), order_row("HBOT-2", created=self.begins + 1000),
            OrderStatus(order_id="HBOT-1", timestamp=2000, status="OrderFailure"),
            OrderStatus(order_id="HBOT-2", timestamp=self.begins + 1000, status="OrderCancelled"))
        before = database.read_bytes()
        code, lines, broker = self.watch([("hbot/bot-1/performance", {CONTROLLER_ID: ladder_report()})] * 3, database)
        self.assertEqual(0, code, lines)
        self.assertRegex(lines[0], r"^listening, the bot can be started now: ")
        self.assertRegex(lines[1], r"^first report: ")
        self.assertEqual([
            "summary: minutes that were watched: 0", "summary: watched until the end: yes", "summary: reports: 3",
            "summary: messages that could not be read: 0", "summary: ladders: 1",
            "summary: ladders that were deployed: 1", "summary: stopped ladders: 0",
            "summary: stopped ladders that were named: 0",
            "summary: a ladder that should be stopped goes on: no", "summary: ladders that are not ready at the end: 0",
            "summary: a ladder that was ready stayed away for a time: no",
            "summary: reports stayed away for a time: no",
            "summary: a connection to the message broker was lost: no",
            "summary: the database could always be read after the first report: yes",
            "summary: the newest run in the database began while this tool was listening: yes",
            "summary: that run has sent events of its orders: yes",
            "summary: STOP - an order without an owner: no", "summary: STOP - a rejected order: no",
            "summary: STOP - a balance that does not add up: no", "summary: STOP - an error that repeats: no",
            "summary: STOP - a restart: no", "result: pass",
        ], lines[2:])
        self.assertEqual(
            [f"hbot/+/{kind}" for kind in ("performance", "events", "log", "status_updates")], broker.topics)
        self.assertEqual(before, database.read_bytes())

    def test_a_ladder_that_is_missing_or_too_many_is_no_pass(self):
        """The bot leaves out a ladder whose configuration it does not accept, and trades with the others."""
        database = self.database(BotRun(id="new", started_ts_ms=self.begins))
        report = ("hbot/bot-1/performance", {CONTROLLER_ID: ladder_report()})
        for ladders, code in ((1, 0), (2, 1)):
            with self.subTest(ladders=ladders):
                result, lines, _ = self.watch([report] * 3, database, ladders=ladders)
                self.assertEqual(code, result, lines)
                self.assertIn("summary: ladders: 1", lines)
                self.assertIn(f"summary: ladders that were deployed: {ladders}", lines)

    def test_a_ladder_that_is_stopped_on_purpose(self):
        """Its manual_kill_switch is on. The bot reports it all the same, without a cycle or always with the same one."""
        database = self.database(BotRun(id="new", started_ts_ms=self.begins))
        runs = {CONTROLLER_ID: ladder_report()}
        nothing, one_cycle = {"stopped_1": {}}, {"stopped_1": ladder_report("SUN-USDT", session_elapsed_s="1")}
        for reason, others, stopped, code in (
            ("it has never had a cycle", nothing, ["stopped_1"], 0),
            ("it repeats its only cycle", one_cycle, ["stopped_1"], 0),
            ("nobody has said that it is stopped", nothing, [], 1),
            ("the bot does not have it", {}, ["stopped_1"], 1),
            ("one of two is missing", nothing, ["stopped_1", "stopped_2"], 1),
        ):
            with self.subTest(reason=reason):
                result, lines, _ = self.watch(
                    [("hbot/bot-1/performance", {**runs, **others})] * 3, database, stopped=stopped)
                self.assertEqual(code, result, lines)
                self.assertIn(f"summary: stopped ladders: {len(set(others) & set(stopped))}", lines)
                self.assertIn(f"summary: stopped ladders that were named: {len(stopped)}", lines)
                self.assertIn("summary: a ladder that should be stopped goes on: no", lines)

    def test_a_lost_connection_to_the_message_broker_is_no_pass(self):
        # An order that is refused in that moment is only in an event, and nobody repeats it.
        report = ("hbot/bot-1/performance", {CONTROLLER_ID: ladder_report()})
        for reason, messages, losses, code in (
            ("this tool was not connected for a moment", [report], 1, 1),
            ("the bot was not", [bot_is_online(), report, bot_is_online(), report], 0, 1),
            ("the bot was not, before its first report", [bot_is_online(), bot_is_online(), report], 0, 1),
            ("the bot was not, and its first message about that was lost", [report, bot_is_online(3600)], 0, 1),
            ("the bot has connected once", [bot_is_online(), report], 0, 0),
            # It was connected when it wrote that message, but the report had been waiting for longer.
            ("the bot has connected once, and has reported before", [report, bot_is_online(), report], 0, 0),
        ):
            with self.subTest(reason=reason):
                database = self.database(BotRun(id="new", started_ts_ms=self.begins), name=f"{reason}.sqlite")
                result, lines, broker = self.watch(messages, database, losses=losses)
                self.assertEqual(code, result, lines)
                self.assertIn(
                    f"summary: a connection to the message broker was lost: {'yes' if code else 'no'}", lines)
                self.assertEqual(code, sum("events can be missing: " in line for line in lines), lines)
                self.assertEqual(4 * (losses + 1), len(broker.topics))
                # Nothing else is wrong.
                self.assertIn("summary: messages that could not be read: 0", lines)
                self.assertFalse(any(line.startswith("STOP") for line in lines))

    def test_a_run_that_the_tool_did_not_see_begin_is_no_pass(self):
        # The reports come from the bot that runs now. But the database is an old copy, or what the exchange refused at
        # the beginning of the run is only in events that nobody has heard.
        report = ("hbot/bot-1/performance", {CONTROLLER_ID: ladder_report()})
        read = watch_first_cycles.read_database
        for reason, rows, begins_too_early in (
            ("a copy of the database from before", [BotRun(id="old", started_ts_ms=1000, ended_ts_ms=2000)], False),
            ("a copy of a run that never ended", [BotRun(id="old", started_ts_ms=1000)], False),
            ("a database without a run", [], False),
            ("the bot begins before the tool listens", [BotRun(id="old", started_ts_ms=1000)], True),
        ):
            with self.subTest(reason=reason):
                name, waiting = f"{reason}.sqlite", [begins_too_early]
                database = self.database(*rows, name=name)

                def read_and_begin(*given):
                    if waiting.pop() if waiting else False:  # the first look is before the tool listens
                        self.database(BotRun(id="new", started_ts_ms=int(time.time() * 1000)), name=name)
                        time.sleep(0.05)
                    return read(*given)

                with patch.object(watch_first_cycles, "read_database", read_and_begin):
                    code, lines, _ = self.watch([report], database)
                self.assertEqual(1, code, lines)
                self.assertIn("summary: the newest run in the database began while this tool was listening: no", lines)
                # Nothing else is wrong.
                self.assertIn("summary: the database could always be read after the first report: yes", lines)
                self.assertIn("summary: ladders that are not ready at the end: 0", lines)
                self.assertFalse(any(line.startswith("STOP") for line in lines))

    def test_a_run_that_sends_no_event_of_its_orders_is_no_pass(self):
        # A bot that reaches the message broker only at its second attempt sends its reports, but none of its events.
        messages = [bot_is_online(), ("hbot/bot-1/performance", {CONTROLLER_ID: ladder_report()})]
        database = self.database(BotRun(id="old", started_ts_ms=1000), BotRun(id="new", started_ts_ms=self.begins))
        code, right_lines, _ = self.watch(messages, database)
        self.assertEqual(0, code, right_lines)
        for reason, events in (
            ("it has sent none", []), ("the only one is of the run before", [created_order(self.begins - 1000)]),
        ):
            with self.subTest(reason=reason):
                code, lines, _ = self.watch(messages, database, events=events)
                self.assertEqual(1, code, lines)
                # Nothing else is wrong. The first two lines have a time.
                self.assertEqual(
                    ["summary: that run has sent events of its orders: no", "result: fail"],
                    [line for line in lines[2:] if line not in right_lines])

    def test_the_name_of_the_deployment_is_enough(self):
        """The API adds a date, a time and a random part to it, which nobody knows before the bot runs."""
        for instance, name, is_it in (
            ("bot-1", "bot-1", True),
            ("bot-1-20261225-042420-034401-899906", "bot-1", True),
            ("bot-1-20261225-042420", "bot-1", True),
            ("bot-1-20261225-042420-034401-899906", "bot-1-20261225-042420-034401-899906", True),
            ("bot-10-20261225-042420-034401-899906", "bot-1", False),
            ("bot-1-xmr-20261225-042420-034401-899906", "bot-1", False),
            ("bot-1-20261201-120000-test-20261225-042420-034401-899906", "bot-1", False),
            ("another-bot-1", "bot-1", False),
            ("botx1", "bot.1", False),
        ):
            with self.subTest(instance=instance, name=name):
                self.assertEqual(is_it, watch_first_cycles.is_named(instance, name))

    def test_only_the_first_bot_of_that_name_is_followed(self):
        database = self.database()
        full_name = "bot-1-20261225-042420-034401-899906"
        report, too_little = ladder_report(), ladder_report(accounting_degraded="True")
        code, lines, _ = self.watch([
            ("hbot/bot-2/performance", {CONTROLLER_ID: too_little}),
            (f"hbot/{full_name}/performance", {CONTROLLER_ID: report}),
            ("hbot/bot-1-20261225-050000-000001-abcdef/performance", {CONTROLLER_ID: too_little}),
            (f"hbot/{full_name}/performance", {CONTROLLER_ID: report}),
        ], database)
        self.assertIn("summary: reports: 2", lines)
        self.assertEqual([], [line for line in lines if line.startswith("STOP")])

    def test_the_bot_can_only_be_started_after_the_tool_listens(self):
        # The line that says so comes after all four subscriptions.
        steps, say = [], watch_first_cycles.say

        async def subscribe(_, topic):
            steps.append(topic)

        def note_and_say(label, value):
            steps.append(label)
            say(label, value)

        database = self.database(BotRun(id="new", started_ts_ms=self.begins))
        with patch.object(StandInBroker, "subscribe", subscribe), \
                patch.object(watch_first_cycles, "say", note_and_say):
            code, lines, _ = self.watch([("hbot/bot-1/performance", {CONTROLLER_ID: ladder_report()})], database)
        self.assertEqual(0, code, lines)
        self.assertEqual([
            *(f"hbot/+/{kind}" for kind in ("performance", "events", "log", "status_updates")),
            "listening, the bot can be started now", "first report"], steps[:6])

    def test_the_database_fires_rules(self):
        database = self.database(
            BotRun(id="new", started_ts_ms=self.begins),
            order_row("HBOT-1", created=self.begins + 1000, controller_id=None),
            OrderStatus(order_id="HBOT-1", timestamp=self.begins + 1000, status="OrderFailure"))
        code, lines, _ = self.watch([("hbot/bot-1/performance", {CONTROLLER_ID: ladder_report()})], database)
        self.assertEqual(1, code)
        self.assertIn("summary: STOP - an order without an owner: yes", lines)
        self.assertIn("summary: STOP - a rejected order: yes", lines)
        self.assertEqual(1, sum(line.startswith("STOP - a rejected order: ") for line in lines))

    def test_an_order_that_was_refused_at_once_is_only_in_the_events(self):
        database = self.database(BotRun(id="new", started_ts_ms=self.begins))
        report = ("hbot/bot-1/performance", {CONTROLLER_ID: ladder_report()})
        code, lines, _ = self.watch([report, failed_order("The exchange has rejected the order")], database)
        self.assertEqual(1, code)
        self.assertIn("summary: STOP - a rejected order: yes", lines)
        self.assertIn("summary: messages that could not be read: 0", lines)

    def test_what_the_database_gets_after_the_last_regular_look_is_seen(self):
        database = self.database(BotRun(id="new", started_ts_ms=5000))
        code, lines, _ = self.watch(
            [("hbot/bot-1/performance", {CONTROLLER_ID: ladder_report()})], database, database_seconds=100,
            later=lambda: self.database(BotRun(id="newer", started_ts_ms=9000)))
        self.assertEqual(1, code)
        self.assertIn("summary: STOP - a restart: yes", lines)

    def test_a_bot_that_begins_twice_during_the_watch_has_restarted(self):
        # The first run ends before it reports anything. So its successor is the first one that the reports know.
        report = ("hbot/bot-1/performance", {CONTROLLER_ID: ladder_report()})
        for reason, messages, runs, fires, code in (
            ("one run", [report], 1, False, 0), ("two runs", [report], 2, True, 1),
            ("two runs, and none has reported", [], 2, True, 1),
        ):
            with self.subTest(reason=reason):
                database = self.database(
                    BotRun(id="old", started_ts_ms=1000),
                    *(BotRun(id=f"new {number}", started_ts_ms=self.begins + number) for number in range(runs)),
                    name=f"{reason}.sqlite")
                result, lines, _ = self.watch(messages, database)
                self.assertEqual(code, result, lines)
                self.assertIn(f"summary: STOP - a restart: {'yes' if fires else 'no'}", lines)
                self.assertEqual(1 if fires else 0, sum(line.startswith("STOP - a restart: ") for line in lines))

    def test_a_first_report_that_comes_later_brings_a_look_at_once(self):
        # The next regular look would only come at the end. The run that is watched has to be known before that.
        database = self.database(BotRun(id="new", started_ts_ms=self.begins))
        looks, read = [], watch_first_cycles.read_database

        def note_and_read(*given):
            looks.append(given)
            return read(*given)

        report = ("hbot/bot-1/performance", {CONTROLLER_ID: ladder_report()})
        with patch.object(watch_first_cycles, "read_database", note_and_read):
            code, lines, _ = self.watch(
                [report], database, database_seconds=100, may_begin=lambda: len(looks) == 2)
        self.assertEqual(0, code, lines)
        self.assertEqual(4, len(looks))  # before the watch, at its beginning, with the first report, and at the end

    def test_a_first_report_during_the_last_look_is_no_pass(self):
        # That look has an order without an owner and a rejected one. But when it began, there was no report, so they
        # could be those of the run before. Nobody has looked since then.
        database = self.database(BotRun(id="new", started_ts_ms=self.begins))
        looks = []

        def read(*given):
            looks.append(given)
            if len(looks) == 3:
                time.sleep(0.5)
            return self.begins, 1, 1, 1

        report = ("hbot/bot-1/performance", {CONTROLLER_ID: ladder_report()})
        with patch.object(watch_first_cycles, "read_database", read):
            code, lines, _ = self.watch(
                [report], database, database_seconds=100, may_begin=lambda: len(looks) == 3)
        self.assertEqual((1, 3), (code, len(looks)), lines)
        self.assertIn("summary: reports: 1", lines)
        self.assertIn("summary: ladders that are not ready at the end: 0", lines)
        self.assertIn("summary: the database could always be read after the first report: no", lines)

    def test_a_database_that_does_not_answer_does_not_hold_up_the_end(self):
        # The connection is lost in a query, so the look never ends by itself. The first one is before the watch begins.
        database = self.database(BotRun(id="new", started_ts_ms=5000))
        for answered, expected_code, expected_looks, expected_line in (
            (0, 2, 1, "fail: the database does not answer"),
            (1, 1, 3, "summary: the database could always be read after the first report: no"),
        ):
            with self.subTest(answered=answered):
                looks, test_is_over = [], threading.Event()
                self.addCleanup(test_is_over.set)

                def read(*given):
                    looks.append(given)
                    if len(looks) > answered:
                        test_is_over.wait(30)
                    return 5000, 0, 0, 0

                begin = time.monotonic()
                with patch.object(watch_first_cycles, "read_database", read), \
                        patch.object(watch_first_cycles, "DATABASE_WAIT", 0.2):
                    code, lines, _ = self.watch(
                        [("hbot/bot-1/performance", {CONTROLLER_ID: ladder_report()})], database, database_seconds=100)
                self.assertLess(time.monotonic() - begin, 20)
                self.assertEqual((expected_code, expected_looks), (code, len(looks)))
                self.assertIn(expected_line, lines)
                self.assertEqual(answered == 1, "summary: watched until the end: yes" in lines)

    def test_a_ladder_that_is_not_ready_does_not_pass(self):
        for reason, report in (
            ("it has no price", ladder_report(**NOT_READY)),
            ("it has not finished a cycle", {"performance": {}, "custom_info": {}}),
        ):
            with self.subTest(reason=reason):
                self.setUp()
                reports = {CONTROLLER_ID: report, "another_ladder_1": ladder_report("SUN-USDT")}
                code, lines, _ = self.watch(
                    [("hbot/bot-1/performance", reports)],
                    self.database(BotRun(id="new", started_ts_ms=self.begins)))
                self.assertEqual(1, code)
                self.assertIn("summary: ladders: 2", lines)
                self.assertIn("summary: ladders that are not ready at the end: 1", lines)

    def test_without_reports_it_does_not_pass(self):
        code, lines, _ = self.watch([], self.database(BotRun(id="new", started_ts_ms=self.begins)))
        self.assertEqual(1, code)
        self.assertIn("summary: reports: 0", lines)

    def test_a_wrong_database_is_an_error_at_once(self):
        code, lines, broker = self.watch([], self.folder / "no such file")
        self.assertEqual((2, ["fail: the file of the database does not exist"]), (code, lines))
        self.assertEqual([], broker.topics)


if __name__ == "__main__":
    unittest.main()
