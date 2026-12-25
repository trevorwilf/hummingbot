"""Does a controller have both a BUY and a SELL row for one spot pair in the database?

    python check_positions.py --database "copy of the database.sqlite"

The old build could leave a stale row behind when a position changed sides. The new build loads both rows, so amounts
and fees count twice, and the rows do not say which one is right. The tool only reads. It numbers the controllers and
does not name them. Use --pair to find out which one a number stands for.
"""

import sys
from collections import defaultdict

import tool_output
from bot_database import add_argument, reading
from tool_output import say

# isort: split
from sqlalchemy import select

from hummingbot.model.position import Position


def main(given=None):
    parser = tool_output.arguments("Find controllers with a BUY and a SELL row for one spot pair. Changes nothing.")
    add_argument(parser)
    parser.add_argument("--pair", type=tool_output.pair, help="only this pair, for example XMR-USDT")
    options = parser.parse_args(given)

    query = select(
        Position.controller_id, Position.connector_name, Position.trading_pair, Position.side, Position.amount)
    if options.pair:
        query = query.where(Position.trading_pair == options.pair)
    with reading(options.database) as connection:
        rows = connection.execute(query).all()

    # The same groups as in the bot, see _initialize_cached_performance of the executor orchestrator.
    positions = defaultdict(lambda: defaultdict(list))
    for controller_id, connector_name, trading_pair, side, amount in rows:
        if "_perpetual" not in connector_name:
            positions[(controller_id, connector_name, trading_pair)][side].append(amount)
    double = [sides for _, sides in sorted(positions.items()) if len(sides) > 1]

    say("rows that were read", len(rows))
    say("controllers with a BUY and a SELL row for one pair", len(double))
    for number, sides in enumerate(double, start=1):
        for side in ("BUY", "SELL"):
            say(f"  number {number}, {side} rows", len(sides[side]))
            say(f"  number {number}, {side} amount", sum(sides[side]))
    return not double


if __name__ == "__main__":
    sys.exit(tool_output.run(main))
