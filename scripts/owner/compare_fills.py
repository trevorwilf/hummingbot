"""Do a ladder's books and the database have every fill that the exchange has?

    python compare_fills.py --since 2026-12-28T00:00:00Z --pair XMR-USDT \\
        --state "copy/ladder.json" --journal "copy/ladder.purse.json" --database "copy/bot.sqlite"

The build that ran until now can miss a fill that arrives while its last orders are cancelled. The tool asks the
exchange for all trades since --since, and compares each order of the ladder that has one with the state file and with
the table TradeFill. It always compares what an order has filled in its whole life. So it asks for the whole order if
the order is older than --since, if the database does not have exactly the trades of the list, or if something differs.
The clocks of the bot and of the exchange can differ, so it also reads the trades of the hour before --since. It changes
nothing. Amounts without another name are in the base asset of the pair.

An order is only right if its coins, its money and its fees are. In the database that holds for each trade: it has to be
there with its id, for this exchange and this pair, as a buy or a sale, with its amount, price and fee. The database has
the fee twice, as it was paid and in the quote asset, and both have to be right. What was paid has to be an amount, as
the connector writes it, and no percentage: the bot's reports would take that off the money of a sale twice. An order
with a fee in another asset is "not comparable", and the result is "fail". The order also needs a row of its own, for
this exchange and this pair. The id that the exchange has given it can be missing there and in its trades, if the answer
to its creation was lost, but it must not be another one.

The books keep only the sum of each executor. If an executor had more than one order, all of them count as right or as
different together. The books drop an executor some time after its last fill was booked, so an order that is no longer
listed was booked and dropped, or missed. Only the journal can tell. It has one sum for each of its parts, and a part is
the time from one opening (or new start amount) to the next one, by the clock of the bot. So a fill belongs to the part
in which the bot got it, if the database knows when that was.

- If all fills of a part add up to the same coins, the same money and the same fees, its orders were booked.
- If a part lacks exactly all of its orders that are no longer listed, and nothing was booked in it after their fills,
  they are missing.
- Everything else stays undecided, because other orders, or pieces of them, can have the same sum. The result is "fail",
  and the lines about the journal say how much it lacks.

A part that begins before --since also has older fills, which nobody has asked for. So a complete answer needs a time
shortly before an opening. But such a part differs for sure if its last booking is older than the newest fill, or if it
has fewer fees than the fills since then and those of the hour before --since together.
"""

import json
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from itertools import chain
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

import tool_output
from bot_database import add_argument, reading
from nonkyc_account import CONSTANTS, NoAnswerError, NonkycAccount, alternate_fee_asset_of, number_of, pair_of, text_of
from tool_output import ToolError, say

# isort: split
from sqlalchemy import select

from controllers._shared.purse_ledger import EPOCH_OPENING_KINDS, PurseError, PurseLedger
from hummingbot.core.data_type.trade_fee import TradeFeeBase
from hummingbot.model.order import Order
from hummingbot.model.trade_fill import TradeFill

DATABASE_STEP = Decimal("0.000001")  # the database cuts each number of a trade off after six decimals
EXACT = Decimal("0.000000001")  # the books keep all decimals, and no exchange has an amount as small as this
CLOCKS_DIFFER_MS = 3600 * 1000  # the time before --since whose trades are read as well
MOST_QUESTIONS = 300  # orders that are asked for one by one
IDS_PER_QUERY = 500
BOOKED = ("base", "quote", "fees")  # what the books have for each executor
NO_EXCHANGE_ID = (None, "", "UNKNOWN")  # in the database, if the answer to the creation of an order was lost
NOTHING = (Decimal(0),) * 3


# -- Three amounts: coins, money and fees. One is None if a fee in another asset hides it. --


def _plus(some, others):
    return [None if None in (a, b) else a + b for a, b in zip(some, others)]


def _minus(some, others):
    return [None if None in (a, b) else a - b for a, b in zip(some, others)]


def _differ(differences):
    """Whether one of them is known and not zero."""
    return any(amount is not None and abs(amount) > EXACT for amount in differences)


def _is_nothing(differences):
    """Whether all of them are known, and zero."""
    return None not in differences and not _differ(differences)


def _total(amounts):
    amounts = list(amounts)
    return None if None in amounts else sum(amounts, Decimal(0))


class Filled(NamedTuple):
    """What some trades come to. No amount has a sign, as in the state file."""
    base: Decimal
    quote: Decimal
    fees: Optional[Decimal]


def _filled_by(trades):
    base, quote, fees = NOTHING
    for trade in trades:
        quantity = number_of(trade, "quantity")
        base += quantity
        quote += quantity * number_of(trade, "price")
        if alternate_fee_asset_of(trade):
            fees = None
        elif fees is not None:
            fees += number_of(trade, "fee")
    return Filled(base, quote, fees)


def _is_buy(trade):
    side = text_of(trade, "side").lower()
    if side not in (CONSTANTS.SIDE_BUY, CONSTANTS.SIDE_SELL):
        raise NoAnswerError()
    return side == CONSTANTS.SIDE_BUY


def _in_the_journal(is_buy, base, quote, fees):
    """The same amounts as the ladder adds them to its journal. The money that a buy costs, or a sale brings, is there
    with its fee."""
    money = None if fees is None else (-quote if is_buy else quote) - fees
    return [base if is_buy else -base, money, fees]


def _flows_of(trades):
    """What the ladder has to add to its journal for some trades."""
    trades = list(trades)
    return _plus(*(
        _in_the_journal(is_buy, *_filled_by(trade for trade in trades if _is_buy(trade) == is_buy))
        for is_buy in (True, False)))


# -- The books --------------------------------------------------------------------


class JournalPart:
    """The journal from one opening to the next one, with its sum of the fills in that time."""

    def __init__(self, opening, ends_ms, rollup, since_ms):
        self.begins_ms, self.ends_ms = opening["ts"] * 1000, ends_ms
        self.is_whole = self.begins_ms >= since_ms  # all fills in its time are known
        self.updated_ms = rollup["last_update_ts"] * 1000 if rollup else float("-inf")  # its last booking
        self._booked = [
            Decimal(rollup[name]) if rollup else Decimal(0)
            for name in ("base_delta_cum", "quote_delta_cum", "fees_quote_cum")]
        self.lacks = [None] * 3  # what the exchange has more than the part; it stays unknown if the part is not whole
        self._has_a_gap = False

    def compare(self, trades, newest_ms):
        """Compare the part with the known fills of the ladder in its time. The bot got the newest one at `newest_ms` or
        later."""
        if self.is_whole:
            self.lacks = _minus(_flows_of(trades), self._booked)
        elif trades:
            # A fee in another asset can only make the sum of the journal larger. So the others have to be in it anyway.
            fees = sum(
                (number_of(trade, "fee") for trade in trades if alternate_fee_asset_of(trade) is None), Decimal(0))
            self._has_a_gap = newest_ms > self.updated_ms or fees - self._booked[2] > EXACT

    @property
    def has_all(self):
        """None if it is not known."""
        if self._has_a_gap or _differ(self.lacks):
            return False
        return None if None in self.lacks else True

    def has_trades(self, unlisted, listed):
        """Whether the part has the trades `unlisted`, whose orders are not in the state file any more: True if it has
        them all, False if it has none of them, None if that is not clear. `listed` is what the executors in the state
        file lack themselves."""
        rest = _minus(self.lacks, listed)
        if _is_nothing(rest):
            return True
        return False if _is_nothing(_minus(rest, _flows_of(unlisted))) else None


class Books:
    """What the copies of the state file and of the journal say."""

    def __init__(self, state_file, journal_file, pair, since_ms):
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
            self.controller_id = state["controller_id"]
            self._booked = {
                executor_id: Filled(*(Decimal(str(entry.get(name, "0"))) for name in BOOKED))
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
            JournalPart(opening, ends_ms, rollups.get(opening["epoch_id"]), since_ms)
            for opening, ends_ms in zip(openings, ends)]

    def booked(self, executor_id):
        """What is booked for an executor, or None if the books do not have it."""
        return self._booked.get(executor_id)

    def part_at(self, moment):
        """The part of the journal that a time in ms belongs to, None if it is older than the journal."""
        return next((part for part in self.parts if part.begins_ms <= moment < part.ends_ms), None)


@dataclass(eq=False)
class Unlisted:
    """The orders of an executor that the state file does not list, and their trades since --since."""
    orders: int
    amount: Decimal  # what the orders have filled in their whole life
    trades: List[Dict[str, Any]]


# -- The database -----------------------------------------------------------------


class StoredTrade(NamedTuple):
    """A trade as the database keeps it."""
    pair: Tuple[str, str, str]  # the pair, its base asset and its quote asset; the bot looks for trades by each of them
    side: str
    amount: Decimal
    price: Decimal
    paid: Optional[Dict[str, Decimal]]  # the fee by its asset, which the bot's own reports use; None if they cannot
    fee: Optional[Decimal]  # the same in the quote asset; None if it was not converted
    order_id: Optional[str]  # of its order, given by the exchange; None if the bot did not know it
    received_ms: Optional[int] = None  # when the bot got the trade, by its own clock


def _cut(amount):
    return amount.quantize(DATABASE_STEP, rounding=ROUND_DOWN)


def _to_be_stored(trade, order_id, pair):
    """What the database has to have for a trade of the exchange."""
    base, quote = pair.split("-")
    other_asset = alternate_fee_asset_of(trade)
    paid = number_of(trade, "alternateFee" if other_asset else "fee")
    return StoredTrade(
        (pair, base, quote), "BUY" if _is_buy(trade) else "SELL", _cut(number_of(trade, "quantity")),
        _cut(number_of(trade, "price")), {other_asset or quote: paid}, None if other_asset else _cut(paid), order_id)


def _paid(trade_fee):
    """The fee of a stored trade by the exact name of its asset, as PerformanceMetrics adds it up. None if the bot's own
    reader does not understand it, or if it has a percentage. The connector only writes amounts. A percentage can come
    to the same fee, but PerformanceMetrics also takes it off the money of a sale, and then the fee once more. While it
    is zero, the type of the fee and the asset of the percentage change nothing, so they are not compared."""
    paid = defaultdict(Decimal)
    try:
        fee = TradeFeeBase.from_json(trade_fee)
        for asset, amount in fee.flat_fees:
            paid[asset] += amount
        is_usable = fee.percent == 0 and all(amount.is_finite() for amount in paid.values())
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None
    return dict(paid) if is_usable else None


def _is_right(expected, stored):
    """The fee in the quote asset is not compared if another asset was paid, and the id of the order is not if the bot
    did not know it."""
    return (
        expected[:4] == stored[:4] and expected.fee in (None, stored.fee)
        and stored.order_id in (None, expected.order_id) and stored.paid is not None
        and not _differ(
            expected.paid.get(asset, Decimal(0)) - stored.paid.get(asset, Decimal(0))
            for asset in expected.paid.keys() | stored.paid.keys()))


def _wrong_trades(trades, stored, order_id, pair):
    """How many trades of an order the database does not have, has in another way, or has although the exchange does not
    know them."""
    expected = {
        (CONSTANTS.EXCHANGE_NAME, text_of(trade, "id")): _to_be_stored(trade, order_id, pair) for trade in trades}
    return sum(
        key not in expected or key not in stored or not _is_right(expected[key], stored[key])
        for key in expected.keys() | stored.keys())


def _amount_to_be_stored(trades):
    return sum((_cut(number_of(trade, "quantity")) for trade in trades), Decimal(0))


def _is_row_of(row, order_id, pair):
    """Whether this row of the table of orders is there, and is the one of the order with that id of the exchange."""
    return (
        row is not None and row.exchange_order_id in (*NO_EXCHANGE_ID, order_id)
        and (row.market, row.symbol, row.base_asset, row.quote_asset)
        == (CONSTANTS.EXCHANGE_NAME, pair, *pair.split("-")))


def _read_orders(connection, column, values):
    """The rows of the orders whose `column` has one of these values."""
    rows, values = [], sorted(values)
    for start in range(0, len(values), IDS_PER_QUERY):
        rows += connection.execute(
            select(Order.id, Order.exchange_order_id, Order.market, Order.symbol, Order.base_asset, Order.quote_asset,
                   Order.controller_id, Order.executor_id, Order.creation_timestamp)
            .where(column.in_(values[start:start + IDS_PER_QUERY]))).all()
    return rows


def _read_fills(connection, client_ids):
    """The trades that the database has for each order, by client id. Those of an order are by the name of the exchange
    and the id of the trade, as in the key of the table."""
    fills, client_ids = defaultdict(dict), sorted(client_ids)
    for start in range(0, len(client_ids), IDS_PER_QUERY):
        for row in connection.execute(
                select(TradeFill.order_id, TradeFill.market, TradeFill.exchange_trade_id, TradeFill.symbol,
                       TradeFill.base_asset, TradeFill.quote_asset, TradeFill.trade_type, TradeFill.amount,
                       TradeFill.price, TradeFill.trade_fee, TradeFill.trade_fee_in_quote, TradeFill.exchange_order_id,
                       TradeFill.received_timestamp_ms)
                .where(TradeFill.order_id.in_(client_ids[start:start + IDS_PER_QUERY]))):
            fills[row.order_id][row.market, row.exchange_trade_id] = StoredTrade(
                (row.symbol, row.base_asset, row.quote_asset), row.trade_type, row.amount, row.price,
                _paid(row.trade_fee), row.trade_fee_in_quote,
                None if row.exchange_order_id in NO_EXCHANGE_ID else row.exchange_order_id, row.received_timestamp_ms)
    return fills


# -- The comparison ---------------------------------------------------------------


class Comparison:
    """The orders for one of the two places that they have to be in, each time as their number and an amount."""

    def __init__(self):
        self.right, self.missing, self.different, self.not_comparable = [], [], [], []

    def add(self, amount, found, expected, is_right, is_fee_known, orders=1):
        """`amount` is what these orders have filled on the exchange. `found` is the amount that the place has, and
        `expected` the one that it should have. `is_right` leaves out a fee that is not known."""
        if is_right:
            (self.right if is_fee_known else self.not_comparable).append((orders, amount))
        elif not found:
            self.missing.append((orders, amount))
        else:
            self.different.append((orders, abs(expected - found)))

    @property
    def has_all(self):
        return not (self.missing or self.different or self.not_comparable)

    def report(self, place):
        for what, entries in (
            ("right", self.right), ("missing", self.missing), ("different", self.different),
            ("not comparable", self.not_comparable),
        ):
            say(f"{place}: {what}", sum(orders for orders, _ in entries))
            say(f"{place}: amount that is {what}", _total(amount for _, amount in entries))


class Exchange:
    """All trades of single orders. Each order is asked for once. `listed` are the trades since --since and those of the
    time before it, by the exchange id of the order."""

    def __init__(self, account, since_ms, listed):
        self._account, self._since_ms, self._listed = account, since_ms, listed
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

    def trades_of(self, order_id, row=None):
        """All trades of an order, by either of its ids. The exchange is asked, unless the `row` of the database says
        that the order is not older than --since: then the list has them all. An order that was asked for once is always
        taken from that answer."""
        if (order_id not in self._orders and row is not None and row.creation_timestamp >= self._since_ms
                and row.exchange_order_id not in NO_EXCHANGE_ID):
            return self._listed.get(row.exchange_order_id, [])
        # An order that was never accepted, or that ended without a fill, can be unknown.
        return (self._order(order_id) or {"trades": []})["trades"]


def main(given=None):
    parser = tool_output.arguments("Compare the fills of the exchange with a ladder's books and with the database.")
    parser.add_argument("--since", required=True, type=tool_output.moment, help="for example 2026-12-28T00:00:00Z")
    parser.add_argument("--pair", required=True, type=tool_output.pair, help="for example XMR-USDT")
    parser.add_argument("--state", required=True, type=Path, metavar="FILE", help="a copy of the ladder's state file")
    parser.add_argument("--journal", required=True, type=Path, metavar="FILE", help="a copy of its purse journal")
    add_argument(parser)
    options = parser.parse_args(given)

    since_ms = int(options.since.timestamp() * 1000)
    books = Books(options.state, options.journal, options.pair, since_ms)
    account = NonkycAccount()
    listed = defaultdict(list)  # by the exchange id of the order
    for trade in account.trades(max(since_ms - CLOCKS_DIFFER_MS, 0)):
        if pair_of(trade) == options.pair:
            listed[text_of(trade, "orderid")].append(trade)
    exchange = Exchange(account, since_ms, listed)

    # Whose orders are they? The trades have only the id of the exchange.
    with reading(options.database) as connection:
        rows = _read_orders(connection, Order.exchange_order_id, listed)
        # If two rows have the same id, one of them is wrong. Then the exchange is asked whose id it is.
        times = Counter(row.exchange_order_id for row in rows)
        known = {
            row.exchange_order_id: row for row in rows
            if row.symbol == options.pair and times[row.exchange_order_id] == 1}
        fills = _read_fills(connection, [row.id for row in known.values()])

    def received(trade):
        """When the bot got a trade, by its own clock. None if the database does not have that."""
        row = known.get(text_of(trade, "orderid"))
        stored = fills[row.id].get((CONSTANTS.EXCHANGE_NAME, text_of(trade, "id"))) if row else None
        return (stored.received_ms or None) if stored else None

    def moment_of(trade):
        """The time of a trade by the clock of the bot, which the journal has too. If nobody knows when the bot got it,
        this is the time of the exchange, but not one before the order was made: if the clock of the exchange is behind,
        the first fill of an order seems to be older than the order."""
        row = known.get(text_of(trade, "orderid"))
        return received(trade) or max(number_of(trade, "timestamp"), row.creation_timestamp if row else 0)

    def by_part(rows):
        """These trades by the part of the journal that they belong to."""
        parts = defaultdict(list)
        for trade in rows:
            parts[books.part_at(moment_of(trade))].append(trade)
        return parts

    # A trade counts if one of the two clocks says that it is new. The others only help with the journal, see below.
    trades, older = defaultdict(list), defaultdict(list)
    for order_id, its_trades in listed.items():
        for trade in its_trades:
            is_new = max(number_of(trade, "timestamp"), moment_of(trade)) >= since_ms
            (trades if is_new else older)[order_id].append(trade)
    client_ids = {order_id: row.id for order_id, row in known.items()}
    for order_id in trades.keys() - known.keys():
        client_ids[order_id] = exchange.client_id(order_id)
    with reading(options.database) as connection:
        # The database can have an order without the id of the exchange, if the answer to its creation was lost.
        by_client_id = {row.id: row for row in _read_orders(connection, Order.id, client_ids.values())}
        for order_id, client_id in client_ids.items():
            if client_id in by_client_id:
                known[order_id] = by_client_id[client_id]
        fills.update(_read_fills(connection, client_ids.values()))
        executor_ids = {row.executor_id for row in known.values()} - {None, ""}
        orders_of_executor = defaultdict(dict)
        for row in _read_orders(connection, Order.executor_id, executor_ids):
            orders_of_executor[row.executor_id][row.id] = row

    def is_of_the_ladder(order_id):
        owner = (known[order_id].controller_id if order_id in known else None) or books.controller_id
        return client_ids[order_id].startswith(CONSTANTS.HBOT_ORDER_ID_PREFIX) and owner == books.controller_id

    ours = [order_id for order_id in trades if is_of_the_ladder(order_id)]

    in_the_database, wrong_trades, wrong_rows = Comparison(), 0, 0
    executors = defaultdict(set)  # an order that the database does not know stands for itself
    for order_id in ours:
        row, stored = known.get(order_id), fills.get(client_ids[order_id], {})
        its_trades = exchange.trades_of(order_id, row)
        if _wrong_trades(its_trades, stored, order_id, options.pair):
            its_trades = exchange.trades_of(order_id)
        wrong, filled = _wrong_trades(its_trades, stored, order_id, options.pair), _filled_by(its_trades)
        has_its_row = _is_row_of(row, order_id, options.pair)
        wrong_trades += wrong
        wrong_rows += not has_its_row
        in_the_database.add(
            filled.base, _total(trade.amount for trade in stored.values()), _amount_to_be_stored(its_trades),
            is_right=has_its_row and not wrong, is_fee_known=filled.fees is not None)
        executors[(row.executor_id if row else None) or order_id].add(order_id)

    in_the_books, only_as_a_sum = Comparison(), 0
    apart = []  # how far the books are from the exchange, for each executor that they list
    apart_in_part = defaultdict(lambda: NOTHING)  # the same as a part of the journal has to lack it
    unlisted = []
    for executor_id, order_ids in executors.items():
        booked = books.booked(executor_id)
        since = [trade for order_id in order_ids for trade in trades[order_id]]
        if booked is None:
            whole = chain(*(exchange.trades_of(order_id, known.get(order_id)) for order_id in order_ids))
            unlisted.append(Unlisted(len(order_ids), _filled_by(whole).base, since))
            continue
        # The executor can have had more orders, which have not filled since then.
        every = {order_id: known.get(order_id) for order_id in order_ids}
        every.update(
            (client_id, row) for client_id, row in orders_of_executor[executor_id].items()
            if client_id not in {client_ids[order_id] for order_id in order_ids})
        its_trades = {order_id: exchange.trades_of(order_id, row) for order_id, row in every.items()}
        if _differ(_minus(_filled_by(chain(*its_trades.values())), booked)):
            its_trades = {order_id: exchange.trades_of(order_id) for order_id in every}
        in_all = _filled_by(chain(*its_trades.values()))
        differences = _minus(in_all, booked)
        in_the_books.add(
            _filled_by(chain(*(its_trades[order_id] for order_id in order_ids))).base, booked.base, in_all.base,
            is_right=not _differ(differences), is_fee_known=in_all.fees is not None, orders=len(order_ids))
        apart.append(differences)
        newest = max(since, key=moment_of)
        part = books.part_at(moment_of(newest))
        apart_in_part[part] = _plus(apart_in_part[part], _in_the_journal(_is_buy(newest), *differences))
        if len(every) > 1:
            only_as_a_sum += len(order_ids)

    def is_surely_in(trade, part):
        """Whether a trade that `by_part` has put into this part cannot belong to the one before it or after it. If only
        the exchange knows its time, it has to be far enough from both ends for that."""
        moment = moment_of(trade)
        return received(trade) is not None or (
            part.begins_ms <= moment - CLOCKS_DIFFER_MS and moment + CLOCKS_DIFFER_MS < part.ends_ms)

    in_part = by_part(trade for order_id in ours for trade in trades[order_id])
    older_in_part = by_part(
        trade for order_id, rows in older.items() if order_id in client_ids and is_of_the_ladder(order_id)
        for trade in rows)
    parts = [part for part in books.parts if part.ends_ms > since_ms or part in in_part]
    for part in parts:
        its_trades = in_part[part]
        if not part.is_whole:  # its sum has the older fills as well, and without them it seems to have enough
            its_trades = its_trades + [trade for trade in older_in_part[part] if is_surely_in(trade, part)]
        part.compare(its_trades, max(
            (received(trade) or moment_of(trade) - CLOCKS_DIFFER_MS for trade in its_trades), default=0))
    unlisted_in_part = by_part(trade for entry in unlisted for trade in entry.trades)
    is_booked = {
        part: part.has_trades(unlisted_in_part[part], apart_in_part[part]) for part in parts if part.is_whole}

    missed, gone, undecided = [], [], []
    for entry in unlisted:
        its_parts = by_part(entry.trades)
        if all(is_booked.get(part) is False
               and all(moment_of(trade) > part.updated_ms and is_surely_in(trade, part) for trade in rows)
               for part, rows in its_parts.items()):
            missed.append(entry)
            continue
        gone.append(entry)
        if not all(is_booked.get(part) for part in its_parts):
            undecided.append(entry)
    in_the_books.missing += [(entry.orders, entry.amount) for entry in missed]

    say("trades of the pair since that time", sum(len(rows) for rows in trades.values()))
    say("orders of the ladder with such trades", len(ours))
    say("orders of anybody else with such trades", len(trades) - len(ours))
    in_the_books.report("books")
    for number, what in enumerate(("quote asset", "fees"), 1):
        say(f"books: difference in the {what}", _total(
            None if amounts[number] is None else abs(amounts[number]) for amounts in apart))
    say("books: orders that they only have as a sum with others", only_as_a_sum)
    say("books: no longer listed", sum(entry.orders for entry in gone))
    say("books: amount that is no longer listed", _total(entry.amount for entry in gone))
    say("books: no longer listed, and the journal does not show that they were booked",
        sum(entry.orders for entry in undecided))
    in_the_database.report("database")
    say("database: trades that are missing, wrong or not known to the exchange", wrong_trades)
    say("database: orders whose own row is missing, or is the one of another order, exchange or pair", wrong_rows)
    say("journal: parts since that time", len(parts))
    say("journal: parts that have all fills", sum(part.has_all is True for part in parts))
    say("journal: parts that differ", sum(part.has_all is False for part in parts))
    say("journal: parts that cannot be decided", sum(part.has_all is None for part in parts))
    for number, what in enumerate(("base asset", "quote asset", "fees")):
        say(f"journal: difference in the {what}", _total(
            None if part.lacks[number] is None else abs(part.lacks[number]) for part in parts))

    return (
        in_the_books.has_all and in_the_database.has_all and not undecided
        and all(part.has_all or (part.has_all is None and not part.is_whole) for part in parts))


if __name__ == "__main__":
    sys.exit(tool_output.run(main))
