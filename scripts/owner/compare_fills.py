"""Do a ladder's books and the database have every fill that the exchange has?

    python compare_fills.py --since 2026-12-28T00:00:00Z --pair XMR-USDT \\
        --state "copy/ladder.json" --journal "copy/ladder.purse.json" --database "copy/bot.sqlite"

The build that ran until now can miss a fill that arrives while its last orders are cancelled. The tool asks the
exchange for all trades since --since, adds them up for each order of the ladder, and compares the sums with the state
file and with the table TradeFill. Where they differ it asks for the whole order again, because an order can have older
trades. It changes nothing. All amounts are in the base asset of the pair.

The books keep only the sum of each executor (one order, or a few that followed each other), and they drop an executor
some time after its last fill was booked. So an order that is "no longer listed" was booked and dropped, or missed. The
journal decides that, but only as a whole and only if --since is not after its last opening: then the sum of all fills
since that opening has to be the same as in the journal.
"""

import json
import sys
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path

import tool_output
from bot_database import add_argument, reading
from nonkyc_account import CONSTANTS, NonkycAccount, number_of, pair_of, text_of
from tool_output import ToolError, say

# isort: split
from sqlalchemy import select

from controllers._shared.purse_ledger import EPOCH_OPENING_KINDS, PurseError, PurseLedger
from hummingbot.model.order import Order
from hummingbot.model.trade_fill import TradeFill

ROUNDING = Decimal("0.000001")  # per trade: the database keeps six decimals
MOST_QUESTIONS = 300  # orders that are asked for one by one
IDS_PER_QUERY = 500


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
        opening = [record for record in records if record["kind"] in EPOCH_OPENING_KINDS][-1]
        self.opened_ms = opening["ts"] * 1000
        self.booked_since_opening = sum(
            Decimal(record["base_delta_cum"]) for record in records
            if record["kind"] == "fills_rollup" and record["epoch_id"] == opening["epoch_id"])
        self.last_booking_ms = (journal.activity_span()[1] or 0) * 1000

    def booked(self, executor_id):
        """The amount that is booked for an executor, or None if the books do not have it."""
        return self._booked.get(executor_id)


class Comparison:
    """Counts and amounts for one of the two places that an order has to be in."""

    def __init__(self):
        self.right = 0
        self.missing, self.different, self.gone = [], [], []

    def add(self, on_the_exchange, trades, found):
        if found is not None and abs(on_the_exchange - found) <= ROUNDING * trades:
            self.right += 1
        elif not found:
            self.missing.append(on_the_exchange)
        else:
            self.different.append(abs(on_the_exchange - found))

    def report(self, place):
        say(f"{place}: right", self.right)
        for what, amounts in (("missing", self.missing), ("different", self.different)):
            say(f"{place}: {what}", len(amounts))
            say(f"{place}: amount that is {what}", sum(amounts, Decimal(0)))


class Exchange:
    """Single orders of the exchange. Each one is asked for once."""

    def __init__(self, account):
        self._account = account
        self._orders = {}

    def _order(self, order_id):
        if order_id not in self._orders:
            if len(self._orders) >= MOST_QUESTIONS:
                raise ToolError("too many orders differ, check the time, the pair and the database")
            self._orders[order_id] = self._account.order(order_id)
        return self._orders[order_id]

    def order_with_trades(self, order_id):
        order = self._order(order_id)
        if order is None:
            raise ToolError("the exchange does not know an order that it has traded")
        return order

    def filled(self, order_id):
        """The amount that an order has filled in its whole life, and in how many trades. One that was never accepted,
        or that ended without a fill, can be unknown."""
        return _sum_of((self._order(order_id) or {"trades": []})["trades"])


def _sum_of(trades):
    """The amount of these trades, and how many there are."""
    return sum((number_of(trade, "quantity") for trade in trades), Decimal(0)), len(trades)


def _read_orders(connection, column, values):
    """The rows of the orders whose `column` has one of these values."""
    rows, values = [], sorted(values)
    for start in range(0, len(values), IDS_PER_QUERY):
        rows += connection.execute(
            select(Order.id, Order.exchange_order_id, Order.symbol, Order.controller_id, Order.executor_id)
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
    exchange = Exchange(account)
    trades = defaultdict(list)  # by the exchange id of the order
    for trade in account.trades(since_ms):
        if pair_of(trade) == options.pair:
            trades[text_of(trade, "orderid")].append(trade)

    # Whose orders are they? The trades have only the id of the exchange.
    with reading(options.database) as connection:
        rows = _read_orders(connection, Order.exchange_order_id, trades)
    known = {row.exchange_order_id: row for row in rows if row.symbol == options.pair}
    client_ids = {order_id: row.id for order_id, row in known.items()}
    for order_id in trades.keys() - known.keys():
        client_ids[order_id] = str(exchange.order_with_trades(order_id).get("userProvidedId") or "")
    with reading(options.database) as connection:
        # The database can have an order without the id of the exchange, if the answer to its creation was lost.
        by_client_id = {row.id: row for row in _read_orders(connection, Order.id, client_ids.values())}
        for order_id, client_id in client_ids.items():
            if client_id in by_client_id:
                known[order_id] = by_client_id[client_id]
        fills = _read_fills(connection, client_ids.values())
        executor_ids = {row.executor_id for row in known.values()} - {None, ""}
        orders_of_executor = defaultdict(set)
        for row in _read_orders(connection, Order.executor_id, executor_ids):
            orders_of_executor[row.executor_id].add(row.id)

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
        filled, count = _sum_of(trades[order_id])
        stored = fills.get(client_ids[order_id])
        if stored is None or abs(filled - stored) > ROUNDING * count:
            filled, count = exchange.filled(order_id)
        in_the_database.add(filled, count, stored)
        executor_id = known[order_id].executor_id if order_id in known else None
        executors[executor_id or order_id].add(order_id)

    in_the_books = Comparison()
    for executor_id, order_ids in executors.items():
        since = [trade for order_id in order_ids for trade in trades[order_id]]
        filled, count = _sum_of(since)
        booked = books.booked(executor_id)
        if booked is None:
            last_ms = max(number_of(trade, "timestamp") for trade in since)
            place = in_the_books.missing if last_ms > books.last_booking_ms else in_the_books.gone
            place.append(filled)
            continue
        if abs(filled - booked) > ROUNDING * count:
            other_orders = orders_of_executor[executor_id] - {client_ids[order_id] for order_id in order_ids}
            whole = [exchange.filled(order_id) for order_id in order_ids | other_orders]
            filled, count = sum(amount for amount, _ in whole), sum(number for _, number in whole)
        in_the_books.add(filled, count, booked)

    say("trades of the pair since that time", sum(len(rows) for rows in trades.values()))
    say("orders of the ladder with such trades", len(ours))
    say("orders of anybody else with such trades", others)
    in_the_books.report("books")
    say("books: no longer listed", len(in_the_books.gone))
    say("books: amount that is no longer listed", sum(in_the_books.gone, Decimal(0)))
    in_the_database.report("database")

    whole_is_right = None
    if since_ms <= books.opened_ms:
        since_opening = [
            trade for order_id in ours for trade in trades[order_id]
            if number_of(trade, "timestamp") >= books.opened_ms]
        bought, _ = _sum_of([trade for trade in since_opening if text_of(trade, "side").lower() == CONSTANTS.SIDE_BUY])
        sold, _ = _sum_of([trade for trade in since_opening if text_of(trade, "side").lower() == CONSTANTS.SIDE_SELL])
        difference = abs(bought - sold - books.booked_since_opening)
        whole_is_right = difference <= ROUNDING * max(1, len(since_opening))
        say("journal: difference of all fills since its last opening", difference)
    say("journal: has all fills since its last opening", whole_is_right)

    return (
        not (in_the_books.missing or in_the_books.different or in_the_database.missing or in_the_database.different)
        and (whole_is_right or (whole_is_right is None and not in_the_books.gone))
    )


if __name__ == "__main__":
    sys.exit(tool_output.run(main))
