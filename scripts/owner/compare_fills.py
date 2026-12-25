"""Do a ladder's books and the database have every fill that the exchange has?

    python compare_fills.py --since 2026-12-28T00:00:00Z --pair XMR-USDT \\
        --state "copy/ladder.json" --journal "copy/ladder.purse.json" --database "copy/bot.sqlite"

The build that ran until now can miss a fill that arrives while its last orders are cancelled. The tool asks the
exchange for all trades since --since, and compares each order of the ladder that has one with the state file and with
the table TradeFill. It always compares what an order has filled in its whole life. So it asks for the whole order if
the order is older than --since, or if something differs. It changes nothing. Amounts without another name are in the
base asset of the pair.

The books keep only the sum of each executor. If an executor had more than one order, all of them count as right or as
different together. The books drop an executor some time after its last fill was booked, so an order that is "no longer
listed" was booked and dropped, or missed. The journal decides that, but only as a whole: it has one sum for each of its
parts, and a part is the time from one opening (or new start amount) to the next one. All fills in that time have to add
up to the same coins, the same money and the same fees. A part cannot be decided if it begins before --since, or if the
coins are the same and the money or the fees are not: buys and sales of the same size can be missing then, or a fee was
only estimated. The result is "fail" if the journal does not decide about an order that is no longer listed.
"""

import json
import sys
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path

import tool_output
from bot_database import add_argument, reading
from nonkyc_account import CONSTANTS, NoAnswerError, NonkycAccount, alternate_fee_asset_of, number_of, pair_of, text_of
from tool_output import ToolError, say

# isort: split
from sqlalchemy import select

from controllers._shared.purse_ledger import EPOCH_OPENING_KINDS, PurseError, PurseLedger
from hummingbot.model.order import Order
from hummingbot.model.trade_fill import TradeFill

DATABASE_ROUNDING = Decimal("0.000001")  # per trade: the database cuts an amount off after six decimals
EXACT = Decimal("0.000000001")  # the books keep all decimals, and no exchange has an amount as small as this
MOST_QUESTIONS = 300  # orders that are asked for one by one
IDS_PER_QUERY = 500


class JournalPart:
    """The journal from one opening to the next one, with its sum of the fills in that time."""

    def __init__(self, opening, ends_ms, rollup):
        self.begins_ms, self.ends_ms = opening["ts"] * 1000, ends_ms
        self._booked = [
            Decimal(rollup[name]) if rollup else Decimal(0)
            for name in ("base_delta_cum", "quote_delta_cum", "fees_quote_cum")]
        self.last_booking_ms = rollup["last_update_ts"] * 1000 if rollup else 0
        self.has_all = None  # not known
        self.differences = [Decimal(0)] * 3  # coins, money and fees

    def compare(self, trades):
        """Compare the part with all fills of the ladder in its time."""
        coins = money = fees = Decimal(0)
        is_fee_known = True
        for trade in trades:
            side = text_of(trade, "side").lower()
            if side not in (CONSTANTS.SIDE_BUY, CONSTANTS.SIDE_SELL):
                raise NoAnswerError()
            quantity = number_of(trade, "quantity") * (1 if side == CONSTANTS.SIDE_BUY else -1)
            coins += quantity
            money -= quantity * number_of(trade, "price")
            if alternate_fee_asset_of(trade):
                is_fee_known = False
            else:
                fees += number_of(trade, "fee")
        self.differences = [abs(a - b) for a, b in zip((coins, money - fees, fees), self._booked)]
        if self.differences[0] > EXACT:
            self.has_all = False
        elif is_fee_known and max(self.differences) <= EXACT:
            self.has_all = True


class Books:
    """What the copies of the state file and of the journal say."""

    def __init__(self, state_file, journal_file, pair):
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
            self.controller_id = state["controller_id"]
            self._booked = {
                executor_id: Decimal(str(entry.get("base", "0")))
                for executor_id, entry in (state.get("booked_fill_progress") or {}).items()
            }
            state_pair, name = state["trading_pair"], state["controller_name"]
        except (OSError, ValueError, KeyError, TypeError, AttributeError, InvalidOperation):
            raise ToolError("the state file cannot be read") from None
        if state_pair != pair:
            raise ToolError("the state file belongs to another pair")
        journal = PurseLedger(
            journal_file, controller_id=self.controller_id, controller_name=name, trading_pair=state_pair)
        try:
            journal.load()
        except PurseError:
            raise ToolError("the journal cannot be read, or it belongs to another ladder") from None
        records = journal.records()
        openings = [record for record in records if record["kind"] in EPOCH_OPENING_KINDS]
        rollups = {record["epoch_id"]: record for record in records if record["kind"] == "fills_rollup"}
        ends = [opening["ts"] * 1000 for opening in openings[1:]] + [float("inf")]
        self.parts = [
            JournalPart(opening, ends_ms, rollups.get(opening["epoch_id"]))
            for opening, ends_ms in zip(openings, ends)]

    def booked(self, executor_id):
        """The amount that is booked for an executor, or None if the books do not have it."""
        return self._booked.get(executor_id)

    def part_of(self, trade):
        """The part of the journal that a trade belongs to, None if it is older than the journal."""
        moment = number_of(trade, "timestamp")
        return next((part for part in self.parts if part.begins_ms <= moment < part.ends_ms), None)


class Comparison:
    """The orders for one of the two places that they have to be in, each time as their number and an amount."""

    def __init__(self):
        self.right, self.missing, self.different = [], [], []

    def add(self, on_the_exchange, found, tolerance, amount=None, orders=1):
        """`on_the_exchange` and `found` are compared. `amount` is what these orders have of it, if that is not all."""
        amount = on_the_exchange if amount is None else amount
        if found is not None and abs(on_the_exchange - found) <= tolerance:
            self.right.append((orders, amount))
        elif not found:
            self.missing.append((orders, amount))
        else:
            self.different.append((orders, abs(on_the_exchange - found)))

    @property
    def has_all(self):
        return not self.missing and not self.different

    def report(self, place):
        for what, entries in (("right", self.right), ("missing", self.missing), ("different", self.different)):
            say(f"{place}: {what}", _orders_in(entries))
            say(f"{place}: amount that is {what}", _amount_in(entries))


def _orders_in(entries):
    return sum(entry[0] for entry in entries)


def _amount_in(entries):
    return sum((entry[1] for entry in entries), Decimal(0))


class Exchange:
    """What single orders have filled in their whole life. Each one is asked for once."""

    def __init__(self, account, since_ms, trades):
        self._account, self._since_ms, self._trades = account, since_ms, trades
        self._orders = {}

    def _order(self, order_id):
        if order_id not in self._orders:
            if len(self._orders) >= MOST_QUESTIONS:
                raise ToolError("too many orders differ, check the time, the pair and the database")
            self._orders[order_id] = self._account.order(order_id)
        return self._orders[order_id]

    def client_id(self, order_id):
        order = self._order(order_id)
        if order is None:
            raise ToolError("the exchange does not know an order that it has traded")
        return str(order.get("userProvidedId") or "")

    def filled(self, order_id, row=None):
        """The amount that an order has filled, and in how many trades. The exchange is asked, unless the `row` of the
        database says that the order is not older than --since: then all its trades are known."""
        if row is not None and row.creation_timestamp >= self._since_ms:
            trades = self._trades.get(order_id, [])
        else:
            # An order that was never accepted, or that ended without a fill, can be unknown.
            trades = (self._order(order_id) or {"trades": []})["trades"]
        return sum((number_of(trade, "quantity") for trade in trades), Decimal(0)), len(trades)


def _read_orders(connection, column, values):
    """The rows of the orders whose `column` has one of these values."""
    rows, values = [], sorted(values)
    for start in range(0, len(values), IDS_PER_QUERY):
        rows += connection.execute(
            select(Order.id, Order.exchange_order_id, Order.symbol, Order.controller_id, Order.executor_id,
                   Order.creation_timestamp)
            .where(column.in_(values[start:start + IDS_PER_QUERY]))).all()
    return rows


def _read_fills(connection, client_ids):
    """The amount that the database has for each order, by client id."""
    amounts, client_ids = defaultdict(Decimal), sorted(client_ids)
    for start in range(0, len(client_ids), IDS_PER_QUERY):
        for client_id, amount in connection.execute(
                select(TradeFill.order_id, TradeFill.amount)
                .where(TradeFill.order_id.in_(client_ids[start:start + IDS_PER_QUERY]))):
            amounts[client_id] += amount
    return amounts


def main(given=None):
    parser = tool_output.arguments("Compare the fills of the exchange with a ladder's books and with the database.")
    parser.add_argument("--since", required=True, type=tool_output.moment, help="for example 2026-12-28T00:00:00Z")
    parser.add_argument("--pair", required=True, type=tool_output.pair, help="for example XMR-USDT")
    parser.add_argument("--state", required=True, type=Path, metavar="FILE", help="a copy of the ladder's state file")
    parser.add_argument("--journal", required=True, type=Path, metavar="FILE", help="a copy of its purse journal")
    add_argument(parser)
    options = parser.parse_args(given)

    books = Books(options.state, options.journal, options.pair)
    since_ms = int(options.since.timestamp() * 1000)
    account = NonkycAccount()
    trades = defaultdict(list)  # by the exchange id of the order
    for trade in account.trades(since_ms):
        if pair_of(trade) == options.pair:
            trades[text_of(trade, "orderid")].append(trade)
    exchange = Exchange(account, since_ms, trades)

    # Whose orders are they? The trades have only the id of the exchange.
    with reading(options.database) as connection:
        rows = _read_orders(connection, Order.exchange_order_id, trades)
    known = {row.exchange_order_id: row for row in rows if row.symbol == options.pair}
    client_ids = {order_id: row.id for order_id, row in known.items()}
    for order_id in trades.keys() - known.keys():
        client_ids[order_id] = exchange.client_id(order_id)
    with reading(options.database) as connection:
        # The database can have an order without the id of the exchange, if the answer to its creation was lost.
        by_client_id = {row.id: row for row in _read_orders(connection, Order.id, client_ids.values())}
        for order_id, client_id in client_ids.items():
            if client_id in by_client_id:
                known[order_id] = by_client_id[client_id]
        fills = _read_fills(connection, client_ids.values())
        executor_ids = {row.executor_id for row in known.values()} - {None, ""}
        orders_of_executor = defaultdict(dict)
        for row in _read_orders(connection, Order.executor_id, executor_ids):
            orders_of_executor[row.executor_id][row.id] = row

    others, ours = 0, []
    for order_id in trades:
        owner = (known[order_id].controller_id if order_id in known else None) or books.controller_id
        if client_ids[order_id].startswith(CONSTANTS.HBOT_ORDER_ID_PREFIX) and owner == books.controller_id:
            ours.append(order_id)
        else:
            others += 1

    in_the_database = Comparison()
    executors = defaultdict(set)  # an order that the database does not know stands for itself
    for order_id in ours:
        filled, count = exchange.filled(order_id, known.get(order_id))
        stored = fills.get(client_ids[order_id])
        if stored is None or abs(filled - stored) > DATABASE_ROUNDING * count:
            filled, count = exchange.filled(order_id)
        in_the_database.add(filled, stored, DATABASE_ROUNDING * count)
        executor_id = known[order_id].executor_id if order_id in known else None
        executors[executor_id or order_id].add(order_id)

    in_the_books, only_as_a_sum = Comparison(), 0
    gone = []  # the orders that are no longer listed, their amount, and the parts of the journal they belong to
    for executor_id, order_ids in executors.items():
        amount = sum(exchange.filled(order_id, known.get(order_id))[0] for order_id in order_ids)
        booked = books.booked(executor_id)
        if booked is None:
            since = [trade for order_id in order_ids for trade in trades[order_id]]
            newest = max(since, key=lambda trade: number_of(trade, "timestamp"))
            part = books.part_of(newest)
            if part is not None and number_of(newest, "timestamp") > part.last_booking_ms:
                in_the_books.missing.append((len(order_ids), amount))
            else:
                gone.append((len(order_ids), amount, {books.part_of(trade) for trade in since}))
            continue
        # The executor can have had more orders, which have not filled since then.
        more = [row for client_id, row in orders_of_executor[executor_id].items()
                if client_id not in {client_ids[order_id] for order_id in order_ids}]
        in_all = amount + sum(exchange.filled(row.id, row)[0] for row in more)
        if abs(in_all - booked) > EXACT:
            amount = sum(exchange.filled(order_id)[0] for order_id in order_ids)
            in_all = amount + sum(exchange.filled(row.id)[0] for row in more)
        in_the_books.add(in_all, booked, EXACT, amount=amount, orders=len(order_ids))
        if len(order_ids) + len(more) > 1:
            only_as_a_sum += len(order_ids)

    parts = [part for part in books.parts if part.ends_ms > since_ms]
    whole_parts = [part for part in parts if part.begins_ms >= since_ms]
    for part in whole_parts:
        part.compare([trade for order_id in ours for trade in trades[order_id] if books.part_of(trade) is part])
    undecided = [entry for entry in gone if not all(part is not None and part.has_all for part in entry[2])]

    say("trades of the pair since that time", sum(len(rows) for rows in trades.values()))
    say("orders of the ladder with such trades", len(ours))
    say("orders of anybody else with such trades", others)
    in_the_books.report("books")
    say("books: orders that they only have as a sum with others", only_as_a_sum)
    say("books: no longer listed", _orders_in(gone))
    say("books: amount that is no longer listed", _amount_in(gone))
    say("books: no longer listed, and the journal does not show that they were booked", _orders_in(undecided))
    in_the_database.report("database")
    say("journal: parts since that time", len(parts))
    say("journal: parts that have all fills", sum(part.has_all is True for part in parts))
    say("journal: parts that differ", sum(part.has_all is False for part in parts))
    say("journal: parts that cannot be decided", sum(part.has_all is None for part in parts))
    for number, what in enumerate(("in the base asset", "in the quote asset", "in the fees")):
        say(f"journal: difference {what}", sum((part.differences[number] for part in whole_parts), Decimal(0)))

    return (
        in_the_books.has_all and in_the_database.has_all and not undecided
        and all(part.has_all for part in whole_parts))


if __name__ == "__main__":
    sys.exit(tool_output.run(main))
