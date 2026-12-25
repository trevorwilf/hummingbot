"""How many open orders does the account have for a pair, and how many of them are the bot's?

    python open_orders.py --pair XMR-USDT

It asks once for the open orders and changes nothing. It needs NONKYC_API_KEY and NONKYC_API_SECRET in the environment.
The result is "fail" if the exchange has sent as many orders as it can send at once, because some may be missing then.
"""

import sys

import tool_output
from nonkyc_account import CONSTANTS, ORDERS_LIMIT, NonkycAccount, pair_of
from tool_output import say


def main(given=None):
    parser = tool_output.arguments("Count the open orders of a pair. Changes nothing.")
    parser.add_argument("--pair", required=True, type=tool_output.pair, help="for example XMR-USDT")
    options = parser.parse_args(given)

    orders = NonkycAccount().orders("active")
    of_the_pair = [order for order in orders if pair_of(order) == options.pair]
    of_the_bot = [
        order for order in of_the_pair
        if str(order.get("userProvidedId") or "").startswith(CONSTANTS.HBOT_ORDER_ID_PREFIX)
    ]
    may_be_incomplete = len(orders) >= ORDERS_LIMIT
    say("open orders of all pairs", len(orders))  # so a mistyped pair does not look like a pair without orders
    say("open orders of the pair", len(of_the_pair))
    say("of these with a client id of the bot", len(of_the_bot))
    say("the list may be incomplete", may_be_incomplete)
    return not may_be_incomplete


if __name__ == "__main__":
    sys.exit(tool_output.run(main))
