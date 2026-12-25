"""Buys for 2 USD and sells it again, to see that orders, fills and fees work on the exchange as the bot expects.

    python funded_test.py --pair XMR-USDT --spend-file "/tools/spend.json"           shows the plan
    python funded_test.py --pair XMR-USDT --spend-file "/tools/spend.json" --live    sends the orders

It needs NONKYC_API_KEY and NONKYC_API_SECRET in the environment. The limits do not depend on what it is told:

- Two orders in its life, a limit buy and the sale of what it bought, and 5 USD for both together. The spend file has
  the intended amount of an order before the order is sent. If the file is damaged, or an order would pass a limit,
  nothing is sent.
- Each of the two orders always has the same client id. So the exchange knows whether the test was already made. If it
  has an order that the spend file does not name, because the file is gone or an old one, nothing is sent.
- An order that does not fill within two minutes is cancelled, by its own id. The tool never cancels by symbol.

If the tool is stopped, or loses its connection, start it again with the same spend file. It first ends the order that
is still open, and then goes on with the next one. What it bought and could not sell stays on the account.
"""

import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from pathlib import Path

import tool_output
from nonkyc_account import CONSTANTS, NoAnswerError, NonkycAccount, RefusedError, number_of, symbol_of, text_of
from tool_output import ToolError, say

LIMIT_USD = Decimal(5)
BUY_USD = Decimal(2)
BUY, SALE = "buy", "sale"
ORDERS = (BUY, SALE)
# No other program uses this prefix. The orders of the bot start with HBOT-.
CLIENT_IDS = {BUY: "HBXT-FUNDED-TEST-BUY", SALE: "HBXT-FUNDED-TEST-SALE"}

FILL_SECONDS = 120  # how long an order may take to fill
END_SECONDS = 60  # how long it may take to learn that a cancelled order has ended
POLL_SECONDS = 3
SETTLE_SECONDS = 5  # until the bought amount can be sold


class SpendFile:
    """The orders that the test has used up. An order counts from the moment it is written here, sent or not."""

    def __init__(self, path):
        self._path = path

    def read(self):
        """The orders as (name, pair, USD), or None if there is no file."""
        try:
            data = self._path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError:
            raise ToolError("the spend file cannot be read, nothing was sent") from None
        try:
            content = json.loads(data)
            orders = [(order["order"], order["pair"], Decimal(order["usd"])) for order in content["orders"]]
            if (
                content["version"] != 1
                or tuple(name for name, _, _ in orders) != ORDERS[:len(orders)]
                or not all(usd.is_finite() and usd > 0 for _, _, usd in orders)
                or sum(usd for _, _, usd in orders) > LIMIT_USD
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

    def add(self, name, pair, usd):
        """Write an order down before it is sent. Raises if the order would pass a limit."""
        orders = self.read()
        if orders is None:
            raise ToolError("the spend file is gone, nothing was sent")
        if len(orders) >= len(ORDERS) or name != ORDERS[len(orders)]:
            raise ToolError("the order is not one of the two of this test, it was not sent")
        if sum(spent for _, _, spent in orders) + usd > LIMIT_USD:
            raise ToolError("the order would pass the limit of 5 USD, it was not sent")
        try:
            descriptor, new_file = tempfile.mkstemp(dir=self._path.parent, prefix=self._path.name, suffix=".new")
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                    self._fill(file, [*orders, (name, pair, usd)])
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
            "orders": [{"order": name, "pair": pair, "usd": str(usd)} for name, pair, usd in orders],
        }, file, indent=2)
        file.flush()
        os.fsync(file.fileno())


class FundedTest:
    def __init__(self, account, spend_file, pair):
        self._account = account
        self._spend_file = spend_file
        self._pair = pair
        self._was_interrupted = False

    def refuse_unknown_orders(self, used):
        """The exchange must not have an order of this test that the spend file does not name."""
        for name in ORDERS[used:]:
            if self._account.order(CLIENT_IDS[name]) is not None:
                raise ToolError(
                    "the exchange has an order of this test that is not in the spend file, nothing was sent")

    def send(self, name, side, quantity, price):
        """Send an order and return it when it has ended."""
        self._spend_file.add(name, self._pair, quantity * price)
        say(f"{name}: sent, for this many USD", quantity * price)
        try:
            self._account.create_limit_order(symbol_of(self._pair), side, quantity, price, CLIENT_IDS[name])
        except RefusedError as error:
            if error.says_order_was_not_created:
                raise
        except NoAnswerError:
            pass  # the exchange can have it all the same
        except KeyboardInterrupt:
            self._was_interrupted = True
        return self.wait_for_its_end(name, FILL_SECONDS)

    def wait_for_its_end(self, name, seconds):
        """Return the order when it has ended. It is cancelled if that takes longer than `seconds`."""
        cancel_from = time.monotonic() + (0 if self._was_interrupted else seconds)
        is_unknown = was_cancelled = False
        while True:
            try:
                try:
                    order = self._account.order(CLIENT_IDS[name])
                    is_unknown = order is None
                    if order is not None and not order["isActive"]:
                        break
                    if order is not None and time.monotonic() >= cancel_from:
                        was_cancelled = True
                        self._account.cancel_order(text_of(order, "id"))
                except (NoAnswerError, RefusedError):
                    pass  # the next look tells what became of it
                if time.monotonic() >= cancel_from + END_SECONDS:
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
        self._report(name, order, was_cancelled)
        if self._was_interrupted:
            raise ToolError("the tool was interrupted. Its order has ended. Start it again to go on")
        return order

    @staticmethod
    def _report(name, order, was_cancelled):
        say(f"{name}: cancelled by this tool, because it did not fill in time", was_cancelled)
        say(f"{name}: filled completely", number_of(order, "remainQuantity") == 0)
        say(f"{name}: filled amount in the base asset", number_of(order, "executedQuantity"))
        say(f"{name}: filled amount in USD",
            sum(number_of(trade, "price") * number_of(trade, "quantity") for trade in order["trades"]))
        say(f"{name}: fee", sum(number_of(trade, "fee") for trade in order["trades"]))


def _run_live(account, spend_file, orders, pair):
    test = FundedTest(account, spend_file, pair)
    used = len(orders or [])
    test.refuse_unknown_orders(used)
    if used == len(ORDERS):
        test.wait_for_its_end(SALE, 0)
        raise ToolError("both orders of the test are used up, a third one is refused")

    symbol = symbol_of(pair)
    market = account.market(symbol)
    if not (market.get("isActive") or market.get("active")):
        raise ToolError("the pair cannot be traded now, nothing was sent")
    step = Decimal(1).scaleb(-int(number_of(market, "quantityDecimals")))
    least_usd = number_of(market, "minQuote") if market.get("isMinQuoteActive") else Decimal(0)

    if used:
        buy = test.wait_for_its_end(BUY, 0)
    else:
        price = account.best_price(symbol, "asks")
        quantity = (BUY_USD / price).quantize(step, rounding=ROUND_DOWN)
        if not quantity or quantity * price < least_usd:
            raise ToolError("2 USD are too little for this pair, nothing was sent")
        if orders is None:
            spend_file.create()
        buy = test.send(BUY, CONSTANTS.SIDE_BUY, quantity, price)
        time.sleep(SETTLE_SECONDS)

    quantity = number_of(buy, "executedQuantity").quantize(step, rounding=ROUND_DOWN)
    price = account.best_price(symbol, "bids")
    if not quantity or quantity * price < least_usd:
        say("sale: there is enough to sell", False)
        return False
    sale = test.send(SALE, CONSTANTS.SIDE_SELL, quantity, price)
    return number_of(buy, "remainQuantity") == 0 and number_of(sale, "remainQuantity") == 0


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
    if any(pair != options.pair for _, pair, _ in orders or []):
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
