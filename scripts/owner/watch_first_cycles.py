"""Watches a bot during its first cycles and says when it should be stopped. It stops and sends nothing itself.

    python watch_first_cycles.py --bot NAME --minutes 30 --database "/home/hummingbot/data/NAME.sqlite"

It listens to the reports and the log lines that the bot sends to the message broker by itself, once a second, and reads
the database every 15 seconds. BROKER_HOST, BROKER_PORT, BROKER_USERNAME and BROKER_PASSWORD come from the environment.

The five stop rules. One that has fired stays fired, and is printed once:

- an order without an owner: a ladder reports orders of its pair that no executor has, or the database has an order of
  this run without a controller;
- a rejected order: the database has an order of this run that failed;
- a balance that does not add up: for 150 seconds the ladders together own more than the wallet has, by more than 1 USD,
  or a ladder has lowered its books to the wallet, or could not load its state or save its books;
- an error that repeats: the same error in the log for the third time, numbers and ids aside;
- a restart: the run of a ladder begins again, or the database has a newer run of a bot.

One line for each change, a summary at the end. Reports that stay away for a minute are no stop rule, but without them
nothing was watched, so the result is "fail" then.
"""

import asyncio
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

import tool_output
from bot_database import add_argument, reading
from tool_output import ToolError, say

# isort: split
import aiomqtt
from sqlalchemy import func, or_, select

from hummingbot.model.bot_run import BotRun
from hummingbot.model.order import Order
from hummingbot.model.order_status import OrderStatus

OWNERLESS = "an order without an owner"
REJECTED = "a rejected order"
BALANCE = "a balance that does not add up"
ERROR = "an error that repeats"
RESTART = "a restart"
STOP_RULES = (OWNERLESS, REJECTED, BALANCE, ERROR, RESTART)

BALANCE_TOLERANCE_USD = Decimal(1)
BALANCE_SECONDS = 150  # a fill reaches the books and the wallet at different times; a ladder itself waits 120 seconds
ERROR_REPEATS = 3
SILENCE_SECONDS = 60
DATABASE_SECONDS = 15
TICK_SECONDS = 1
RECONNECT_SECONDS = 5


class StopRules:
    """What the bot has reported, and which rules have fired. `now` is always a number of seconds that only grows."""

    def __init__(self, now):
        self.fired = []
        self.reports = 0
        self.unreadable = 0
        self.was_silent = False
        self.database_failed = False
        self._is_silent = False
        self._last_report = now
        self._ladders = {}  # the newest report of each ladder, by its id
        self._elapsed = {}
        self._too_little_since = {}
        self._lowered = {}  # how often each ladder had lowered its books when it was first seen
        self._errors = Counter()
        self._run = None

    @property
    def ladders(self):
        return len(self._ladders)

    @staticmethod
    def _print(change):
        say(change, datetime.now(timezone.utc))

    def _fire(self, rule):
        if rule not in self.fired:
            self.fired.append(rule)
            self._print(f"STOP - {rule}")

    def receive(self, kind, payload, now):
        """A message of the bot: a "performance" report or a "log" line."""
        try:
            message = json.loads(payload)
            if kind == "log":
                self._log(message)
            else:
                self._report(message, now)
        except (ValueError, KeyError, TypeError, AttributeError, InvalidOperation):
            self.unreadable += 1

    def _report(self, message, now):
        if not self.reports:
            self._print("first report")
        elif self._is_silent:
            self._print("the reports are back")
        self.reports += 1
        self._is_silent = False
        self._last_report = now
        for controller_id, report in message.items():
            info = report.get("custom_info") or {}  # empty before the first cycle and at the end of the bot
            if info.get("strategy") != "range_inventory_ladder":
                continue
            self._ladders[controller_id] = info
            if Decimal(str(info["unowned_connector_orders"]["count"])) > 0:
                self._fire(OWNERLESS)
            if info["accounting_degraded"] == "True" or info["state_recovery_reason"]:
                self._fire(BALANCE)
            # A ladder that alone owns more than the wallet has lowers its books after 120 seconds. From then on its
            # report adds up again, so the comparison with the wallet never sees it for long enough.
            purse = info["purse"]
            if purse["purse_ready"]:  # until the journal is loaded, the count is zero
                if purse["reanchor_count"] > self._lowered.setdefault(controller_id, purse["reanchor_count"]):
                    self._fire(BALANCE)
            elapsed = Decimal(info["session_elapsed_s"])
            if elapsed > 0:  # it is also zero while the ladder has no price
                if elapsed < self._elapsed.get(controller_id, 0) - 1:
                    self._fire(RESTART)
                self._elapsed[controller_id] = elapsed
        self._compare_with_the_wallet(now)

    def _compare_with_the_wallet(self, now):
        owned, wallet, price = defaultdict(Decimal), {}, {}
        for info in self._ladders.values():
            base, quote = info["trading_pair"].split("-")
            for asset, kind, its_price in ((base, "base", Decimal(info["reference_price"])), (quote, "quote", 1)):
                key = (info["connector"], asset)
                owned[key] += Decimal(info[f"managed_{kind}_total"])
                wallet[key], price[key] = Decimal(info[f"total_{kind}_balance"]), its_price
        for key in owned:
            if (owned[key] - wallet[key]) * price[key] <= BALANCE_TOLERANCE_USD:
                self._too_little_since.pop(key, None)
            elif now - self._too_little_since.setdefault(key, now) >= BALANCE_SECONDS:
                self._fire(BALANCE)

    def _log(self, message):
        if message["level_name"] in ("ERROR", "CRITICAL"):
            # Numbers, ids and times differ from one time to the next. The text is only compared, never printed.
            text = re.sub(r"[\w-]*\d[\w.:-]*", "#", str(message["msg"])[:500])
            self._errors[(message["logger_name"], text)] += 1
            if max(self._errors.values()) >= ERROR_REPEATS:
                self._fire(ERROR)

    def database(self, facts):
        """What the database has: the start of its newest run, and the counts since then. None if it cannot be read."""
        if facts is None:
            if not self.database_failed:
                self._print("the database cannot be read")
            self.database_failed = True
            return
        run, ownerless, rejected = facts
        if self._run is None:
            self._run = run or 0
        if (run or 0) > self._run:
            self._fire(RESTART)
        if ownerless:
            self._fire(OWNERLESS)
        if rejected:
            self._fire(REJECTED)

    def look_for_silence(self, now):
        if now - self._last_report >= SILENCE_SECONDS and not self._is_silent:
            self._is_silent = self.was_silent = True
            self._print("no reports for a minute")


def read_database(file, otherwise_since_ms):
    """The start of the newest run in ms, and since then: the orders without a controller, and those that failed."""
    with reading(file) as connection:
        run = connection.execute(select(func.max(BotRun.started_ts_ms))).scalar()
        since = otherwise_since_ms if run is None else run
        ownerless = connection.execute(
            select(func.count()).select_from(Order)
            .where(Order.creation_timestamp >= since, or_(Order.controller_id.is_(None), Order.controller_id == ""))
        ).scalar()
        rejected = connection.execute(
            select(func.count()).select_from(OrderStatus)
            .where(OrderStatus.timestamp >= since, OrderStatus.status == "OrderFailure")).scalar()
    return run, ownerless, rejected


async def _listen(rules, bot):
    """Hand every message of the bot to the rules, and connect again when the connection is lost."""
    while True:
        try:
            async with aiomqtt.Client(
                hostname=os.environ.get("BROKER_HOST", "127.0.0.1"), port=int(os.environ.get("BROKER_PORT", "1883")),
                username=os.environ.get("BROKER_USERNAME") or None, password=os.environ.get("BROKER_PASSWORD") or None,
            ) as client:
                for kind in ("performance", "log"):
                    await client.subscribe(f"hbot/{bot}/{kind}")
                async for message in client.messages:
                    rules.receive(str(message.topic).rsplit("/", 1)[1], message.payload, time.monotonic())
        except aiomqtt.MqttError:
            pass
        await asyncio.sleep(RECONNECT_SECONDS)


async def _watch(rules, bot, seconds, database):
    started_ms = int(time.time() * 1000)
    end = time.monotonic() + seconds
    next_look = 0.0
    listener = asyncio.create_task(_listen(rules, bot))
    try:
        while time.monotonic() < end:
            await asyncio.sleep(TICK_SECONDS)
            if listener.done():
                listener.result()  # it only ends with an error
            rules.look_for_silence(time.monotonic())
            # Before the first report, the newest run in the database can be the one before this bot.
            if rules.reports and time.monotonic() >= next_look:
                try:
                    facts = await asyncio.to_thread(read_database, database, started_ms)
                except ToolError:
                    facts = None
                rules.database(facts)
                next_look = time.monotonic() + DATABASE_SECONDS
    finally:
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)


def _bot_name(text):
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", text):
        raise ValueError
    return text


def _minutes(text):
    if not 1 <= int(text) <= 240:
        raise ValueError
    return int(text)


def main(given=None):
    parser = tool_output.arguments("Watch the first cycles of a bot. It only reports, it stops nothing.")
    parser.add_argument("--bot", required=True, type=_bot_name, metavar="NAME", help="the name of the bot's instance")
    parser.add_argument("--minutes", type=_minutes, default=30, help="how long to watch, 1 to 240 (default: 30)")
    add_argument(parser)
    options = parser.parse_args(given)

    read_database(options.database, 0)  # a wrong file or address is an error now and not after a minute
    begin = time.monotonic()
    rules = StopRules(begin)
    try:
        asyncio.run(_watch(rules, options.bot, options.minutes * 60, options.database))
        was_complete = True
    except KeyboardInterrupt:
        was_complete = False

    say("summary: minutes that were watched", int((time.monotonic() - begin) / 60))
    say("summary: watched until the end", was_complete)
    say("summary: reports", rules.reports)
    say("summary: messages that could not be read", rules.unreadable)
    say("summary: ladders", rules.ladders)
    say("summary: reports stayed away for a time", rules.was_silent)
    say("summary: the database could always be read", not rules.database_failed)
    for rule in STOP_RULES:
        say(f"summary: STOP - {rule}", rule in rules.fired)
    return bool(
        was_complete and rules.ladders
        and not (rules.fired or rules.unreadable or rules.was_silent or rules.database_failed))


if __name__ == "__main__":
    sys.exit(tool_output.run(main))
