"""Buys for 2 USD and sells it again, to see that orders, fills and fees work on the exchange as the bot expects.

    python funded_test.py --pair XMR-USDT --spend-file "/tools/spend.json"           shows the plan
    python funded_test.py --pair XMR-USDT --spend-file "/tools/spend.json" --live    sends the orders

It needs NONKYC_API_KEY and NONKYC_API_SECRET in the environment. The limits do not depend on what it is told:

- Two orders in its life, a limit buy and the sale of what it bought, and 5 USD for both together. The spend file has
  the intended quantity, price and amount of an order before the order is sent. If the file is damaged, or an order
  would pass a limit, nothing is sent.
- Each of the two orders always has the same client id. So the exchange knows whether the test was already made. If it
  has an order that the spend file does not name, because the file is gone or an old one, nothing is sent.
- An order that does not fill within two minutes is cancelled, by its own client id, which no other order has. That does
  not need an answer about the order, so it is also done if the exchange cannot show it. After the exchange has
  confirmed it, the tool only looks, unless the order is still shown as open. After three answers to a cancellation it
  only looks in any case. The tool never cancels by symbol, or by an id that it was told.
- An order has only ended if the exchange says so without a contradiction: it is the order in the spend file, it is not
  active, its status is a final one, its trades add up to what it has filled, and each of them says what fee was paid in
  which asset. It also has every trade that the exchange has shown of it before, with the same amount, price and fee.
  Otherwise the tool goes on as with an open order. It asks again, cancels it when its time is over, and sells nothing.

If the tool is stopped, or loses its connection, start it again with the same spend file. It first ends the order that
is still open, and then goes on with the next one. What it bought and could not sell stays on the account. If the buy
paid its fee in coins, as many are kept back for the fee of the sale. A sale that took more coins than the buy had left
is a "fail", because it used some that the account had before.
"""

import contextlib
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from pathlib import Path
from typing import NamedTuple

import tool_output
from nonkyc_account import (
    CONSTANTS,
    NoAnswerError,
    NonkycAccount,
    RefusedError,
    alternate_fee_asset_of,
    number_of,
    pair_of,
    symbol_of,
    text_of,
)
from tool_output import ToolError, fixed_texts, say

# isort: split
from hummingbot.core.data_type.in_flight_order import OrderState

LIMIT_USD = Decimal(5)
BUY_USD = Decimal(2)
BUY, SALE = "buy", "sale"
ORDERS = (BUY, SALE)
SIDES = {BUY: CONSTANTS.SIDE_BUY, SALE: CONSTANTS.SIDE_SELL}
# No other program uses this prefix. The orders of the bot start with HBOT-.
CLIENT_IDS = {BUY: "HBXT-FUNDED-TEST-BUY", SALE: "HBXT-FUNDED-TEST-SALE"}
# The final ones of the states that the connector knows. A status that it does not know counts as open, as there.
ENDS = dict(zip(
    (OrderState.FILLED, OrderState.CANCELED, OrderState.FAILED),
    fixed_texts("filled", "cancelled or expired", "rejected")))

FILL_SECONDS = 120  # how long an order may take to fill
END_SECONDS = 60  # how long it may take to learn that a cancelled order has ended
POLL_SECONDS = 3
MOST_CANCELLATIONS = 3  # of one order that the exchange has answered, with a confirmation or a refusal
SETTLE_SECONDS = 5  # until the bought amount can be sold


class PlannedOrder(NamedTuple):
    """An order as it is written down and sent."""
    name: str
    pair: str
    quantity: Decimal
    price: Decimal

    @property
    def usd(self):
        return self.quantity * self.price


class SpendFile:
    """The orders that the test has used up. An order counts from the moment it is written here, sent or not."""

    def __init__(self, path):
        self._path = path

    def read(self):
        """The orders, or None if there is no file."""
        try:
            data = self._path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError:
            raise ToolError("the spend file cannot be read, nothing was sent") from None
        try:
            content = json.loads(data)
            orders = [
                PlannedOrder(row["order"], row["pair"], Decimal(row["quantity"]), Decimal(row["price"]))
                for row in content["orders"]]
            if (
                content["version"] != 1
                or tuple(order.name for order in orders) != ORDERS[:len(orders)]
                or not all(order.usd.is_finite() and order.quantity > 0 and order.price > 0 for order in orders)
                # The amount is there twice, so a changed digit is noticed and does not make room for more.
                or [order.usd for order in orders] != [Decimal(row["usd"]) for row in content["orders"]]
                or sum(order.usd for order in orders) > LIMIT_USD
            ):
                raise ValueError
        except (ValueError, KeyError, TypeError, InvalidOperation):
            raise ToolError("the spend file is damaged, nothing was sent") from None
        return orders

    def create(self):
        try:
            with self._path.open("x", encoding="utf-8") as file:
                self._fill(file, [])
        except OSError:
            raise ToolError("the spend file cannot be written, nothing was sent") from None

    def add(self, order):
        """Write an order down before it is sent. Raises if the order would pass a limit."""
        orders = self.read()
        if orders is None:
            raise ToolError("the spend file is gone, nothing was sent")
        if len(orders) >= len(ORDERS) or order.name != ORDERS[len(orders)]:
            raise ToolError("the order is not one of the two of this test, it was not sent")
        if sum(spent.usd for spent in orders) + order.usd > LIMIT_USD:
            raise ToolError("the order would pass the limit of 5 USD, it was not sent")
        try:
            descriptor, new_file = tempfile.mkstemp(dir=self._path.parent, prefix=self._path.name, suffix=".new")
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                    self._fill(file, [*orders, order])
                os.replace(new_file, self._path)
            except BaseException:
                os.unlink(new_file)
                raise
        except OSError:
            raise ToolError("the spend file cannot be written, the order was not sent") from None

    @staticmethod
    def _fill(file, orders):
        json.dump({
            "version": 1, "written": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "orders": [{
                "order": order.name, "pair": order.pair, "quantity": str(order.quantity), "price": str(order.price),
                "usd": str(order.usd)} for order in orders],
        }, file, indent=2)
        file.flush()
        os.fsync(file.fileno())


class FundedTest:
    def __init__(self, account, spend_file):
        self._account = account
        self._spend_file = spend_file
        self._was_interrupted = False

    def refuse_unknown_orders(self, used):
        """The exchange must not have an order of this test that the spend file does not name."""
        for name in ORDERS[used:]:
            if self._account.order(CLIENT_IDS[name]) is not None:
                raise ToolError(
                    "the exchange has an order of this test that is not in the spend file, nothing was sent")

    def send(self, order):
        """Send an order and return what the exchange has of it when it has ended."""
        self._spend_file.add(order)
        say(f"{order.name}: sent, for this many USD", order.usd)
        try:
            self._account.create_limit_order(
                symbol_of(order.pair), SIDES[order.name], order.quantity, order.price, CLIENT_IDS[order.name])
        except RefusedError as error:
            if error.says_order_was_not_created:
                raise
        except NoAnswerError:
            pass  # the exchange can have it all the same
        except KeyboardInterrupt:
            self._was_interrupted = True
        return self.wait_for_its_end(order, FILL_SECONDS)

    def wait_for_its_end(self, order, seconds):
        """Return what the exchange has of the order when it has ended. It is cancelled if that takes longer than
        `seconds`."""
        client_id = CLIENT_IDS[order.name]
        cancel_from = time.monotonic() + (0 if self._was_interrupted else seconds)
        was_cancel_sent = was_cancel_confirmed = False
        answered = 0  # cancellations
        most_filled, seen = Decimal(0), {}  # an old answer can come after a newer one, and has less
        while True:
            is_unknown = is_open = False
            try:
                self._keep_a_pause(cancel_from + END_SECONDS)
                with contextlib.suppress(NoAnswerError, RefusedError):  # the next look can have an answer
                    answer = self._account.order(client_id)
                    is_unknown = answer is None
                    if not is_unknown:
                        end = _end_of(order, answer)
                        filled, trades = _fills_in(order, answer)
                        if end is not None and filled >= most_filled and _has_all(trades, seen):
                            break
                        # What was read first stays. If a later answer says something else, nobody knows which is right.
                        known = {trade_id: terms for trade_id, terms in seen.items() if terms}
                        most_filled, seen = max(most_filled, filled), {**seen, **trades, **known}
                        is_open = answer["isActive"] and _state_of(answer) not in ENDS
                # The order can be open although the look had no answer. But the exchange can block a key that keeps
                # sending wrong requests, and it can go on showing an order as open that it has cancelled. So there is
                # an end to it. And if it does not show the order as open, one cancellation is enough that it has
                # confirmed, or that was sent for an order that it does not know.
                is_enough = answered >= MOST_CANCELLATIONS or (
                    not is_open and (was_cancel_confirmed or (is_unknown and was_cancel_sent)))
                if time.monotonic() >= cancel_from and not is_enough:
                    self._keep_a_pause(cancel_from + END_SECONDS)
                    was_cancel_sent = True
                    try:  # the next look tells what became of it
                        was_cancel_confirmed = self._account.cancel_order(client_id)
                        answered += 1
                    except RefusedError as error:
                        answered += error.says_request_was_wrong
                    except NoAnswerError:
                        pass
                if time.monotonic() >= cancel_from + END_SECONDS:
                    say(f"{order.name}: this tool asked for its cancellation", was_cancel_sent)
                    raise ToolError(
                        "the exchange does not know the order. If it was sent a few minutes ago, start the tool again"
                        if is_unknown else
                        "it is not known whether the order has ended. It can still be open. Start the tool again")
                time.sleep(POLL_SECONDS)
            except KeyboardInterrupt:
                if self._was_interrupted:
                    raise
                self._was_interrupted = True
                cancel_from = time.monotonic()
        self._report(order, answer, end, was_cancel_sent)
        if self._was_interrupted:
            raise ToolError("the tool was interrupted. Its order has ended. Start it again to go on")
        return answer

    def _keep_a_pause(self, end):
        """Wait as long as the exchange has asked for. Every request about an open order comes after this."""
        pause = self._account.seconds_paused
        if pause:
            if time.monotonic() + pause >= end:
                raise ToolError(
                    "the exchange asks for a long pause. The order can still be open. Start the tool again later")
            time.sleep(pause)

    @staticmethod
    def _report(order, answer, end, was_cancel_sent):
        name = order.name
        # Two lines, because the order can have filled, or have been rejected, before its cancellation arrived.
        say(f"{name}: this tool asked for its cancellation", was_cancel_sent)
        say(f"{name}: how it ended", ENDS[end])
        say(f"{name}: filled completely", _is_complete(order, answer))
        say(f"{name}: filled amount in the base asset", number_of(answer, "executedQuantity"))
        say(f"{name}: filled amount in USD",
            sum(number_of(trade, "price") * number_of(trade, "quantity") for trade in answer["trades"]))
        has_other_fee = any(alternate_fee_asset_of(trade) for trade in answer["trades"])
        # A fee in another asset has no amount in USD here. It is unknown then, and not zero.
        say(f"{name}: fee", None if has_other_fee else sum(number_of(trade, "fee") for trade in answer["trades"]))
        if has_other_fee:
            say(f"{name}: fee that was paid in the base asset", _fee_in_base(order, answer))


def _state_of(answer):
    return CONSTANTS.ORDER_STATE.get(text_of(answer, "status"))


def _is_about(order, answer):
    return (
        text_of(answer, "userProvidedId") == CLIENT_IDS[order.name]
        and pair_of(answer) == order.pair
        and text_of(answer, "side").lower() == SIDES[order.name]
        and number_of(answer, "quantity") == order.quantity
        and number_of(answer, "price") == order.price)


def _terms_of(trade):
    """The amount, the price, and the fee with its asset if that is not the quote asset. They decide how much can be
    sold, and never change. None if one of them cannot be read."""
    try:
        asset = alternate_fee_asset_of(trade)
        fee = number_of(trade, "alternateFee" if asset else "fee")
        return number_of(trade, "quantity"), number_of(trade, "price"), fee, asset
    except NoAnswerError:
        return None


def _fills_in(order, answer):
    """How much of the order has filled according to the answer, and the terms of its trades by their ids. Nothing if
    the answer cannot be right."""
    try:
        trades = {text_of(trade, "id"): _terms_of(trade) for trade in answer["trades"]}
        filled = max(
            number_of(answer, "executedQuantity"), sum(number_of(trade, "quantity") for trade in answer["trades"]))
        if _is_about(order, answer) and filled <= order.quantity:
            return filled, trades
    except NoAnswerError:  # one of the fields cannot be read
        pass
    return Decimal(0), {}


def _has_all(trades, seen):
    """Whether these trades have all that were seen before, and with the same terms, if those could be read."""
    return all(trade_id in trades and terms in (None, trades[trade_id]) for trade_id, terms in seen.items())


def _end_of(order, answer):
    """The final state of the order, one of ENDS. None if the answer does not show without a contradiction that it has
    ended: the order can still be open then."""
    try:
        state = _state_of(answer)
        filled = number_of(answer, "executedQuantity")
        has_ended = (
            not answer["isActive"]
            and state in ENDS
            and _is_about(order, answer)
            and all(_terms_of(trade) for trade in answer["trades"])
            and filled == sum(number_of(trade, "quantity") for trade in answer["trades"])
            and (filled == order.quantity if state == OrderState.FILLED else filled <= order.quantity))
    except NoAnswerError:  # one of the fields cannot be read
        return None
    return state if has_ended else None


def _is_complete(order, answer):
    return number_of(answer, "executedQuantity") == order.quantity


def _fee_in_base(order, answer):
    """What the exchange has kept of the bought asset. Only the rest can be sold."""
    base = order.pair.partition("-")[0]
    return sum((
        number_of(trade, "alternateFee") for trade in answer["trades"]
        if (alternate_fee_asset_of(trade) or "").upper() == base), Decimal(0))


def _run_live(account, spend_file, orders, pair):
    test = FundedTest(account, spend_file)
    used = len(orders or [])
    test.refuse_unknown_orders(used)
    if used == len(ORDERS):
        test.wait_for_its_end(orders[-1], 0)
        raise ToolError("both orders of the test are used up, a third one is refused")

    symbol = symbol_of(pair)
    market = account.market(symbol)
    if not (market.get("isActive") or market.get("active")):
        raise ToolError("the pair cannot be traded now, nothing was sent")
    step = Decimal(1).scaleb(-int(number_of(market, "quantityDecimals")))
    least_usd = number_of(market, "minQuote") if market.get("isMinQuoteActive") else Decimal(0)

    if used:
        buy = orders[0]
        bought = test.wait_for_its_end(buy, 0)
    else:
        price = account.best_price(symbol, "asks")
        buy = PlannedOrder(BUY, pair, (BUY_USD / price).quantize(step, rounding=ROUND_DOWN), price)
        if not buy.quantity or buy.usd < least_usd:
            raise ToolError("2 USD are too little for this pair, nothing was sent")
        if orders is None:
            spend_file.create()
        bought = test.send(buy)
        time.sleep(SETTLE_SECONDS)

    buy_fee = _fee_in_base(buy, bought)
    left = number_of(bought, "executedQuantity") - buy_fee
    price = account.best_price(symbol, "bids")
    # The sale can cost coins as well, but not more than the buy, because it is not larger.
    sale = PlannedOrder(SALE, pair, (left - buy_fee).quantize(step, rounding=ROUND_DOWN), price)
    if sale.quantity <= 0 or sale.usd < least_usd:
        say("sale: there is enough to sell", False)
        return False
    sold = test.send(sale)
    # The exchange can also take a fee in coins only for the sale. Nobody knows that before it is made.
    taken = max(number_of(sold, "executedQuantity") + _fee_in_base(sale, sold) - left, Decimal(0))
    say("sale: coins that it took from what the account had before the test", taken)
    return _is_complete(buy, bought) and _is_complete(sale, sold) and not taken


def main(given=None):
    parser = tool_output.arguments("Buy for 2 USD and sell it again, once. Without --live it only shows the plan.")
    parser.add_argument("--pair", required=True, type=tool_output.pair, help="a pair with USDT, for example XMR-USDT")
    parser.add_argument("--spend-file", required=True, type=Path, metavar="FILE",
                        help="where the orders are written down; the first run with --live creates it")
    parser.add_argument("--live", action="store_true", help="send the orders")
    options = parser.parse_args(given)
    if not options.pair.endswith("-USDT"):
        raise ToolError("the limit is in USD, so the pair has to end with USDT")

    spend_file = SpendFile(options.spend_file)
    orders = spend_file.read()
    if any(order.pair != options.pair for order in orders or []):
        raise ToolError("the spend file belongs to a test with another pair")
    say("plan: a limit buy at the best ask, for USD", BUY_USD)
    say("plan: then a limit sale at the best bid of what it bought, orders in all", len(ORDERS))
    say("plan: both orders together stay below USD", LIMIT_USD)
    say("plan: an order that has not filled is cancelled after seconds", FILL_SECONDS)
    say("plan: orders that are used up already", len(orders or []))
    say("plan: orders are sent", options.live)
    if not options.live:
        return True
    return _run_live(NonkycAccount(), spend_file, orders, options.pair)


if __name__ == "__main__":
    sys.exit(tool_output.run(main))
