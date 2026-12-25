"""Watches a bot during its first cycles and says when it should be stopped. It stops and sends nothing itself.

    python watch_first_cycles.py --bot NAME --ladders 2 --minutes 30 --database "/home/hummingbot/data/NAME.sqlite"

It listens to the reports, the events and the log lines that the bot sends to the message broker by itself, and reads
the database every 15 seconds and once more at the end. BROKER_HOST, BROKER_PORT, BROKER_USERNAME and BROKER_PASSWORD
come from the environment. Start it first, and the bot only after its line "listening, the bot can be started now": an
order that the exchange refuses at once is only in the events (`mqtt_events` of the bot's client configuration, which is
on by default), and nobody repeats an event.

NAME is the `instance_name` of the deployment. The API adds the date, the time and a random part to it, and nobody knows
those before the bot runs. So the tool follows the first bot that sends something under that name, with or without such
an addition, and no other one. The whole name of a bot works too.

`--ladders` is how many ladders were deployed. The bot leaves out one whose configuration it does not accept, with one line
in its log, and trades with the others. Another number of ladders that report is a "fail". A ladder whose
`manual_kill_switch` is on is not one of them: name it with `--stopped ID`, once for each. It has to report, or the bot does
not have it at all, and its cycles have to stand still. Whether it has no order, the exchange has to say.

The five stop rules. One that has fired stays fired, and is printed once:

- an order without an owner: a ladder reports orders of its pair that no executor has, or the database has an order of
  this run without a controller;
- a rejected order: an event says that an order has failed, or the database has an order of this run that failed. One
  that the connector itself held back for a moment, after a lost connection, does not count;
- a balance that does not add up: for 150 seconds the ladders together own more than the wallet has, by more than 1 USD,
  or a ladder has lowered its books to the wallet, or could not load its state or save its books. A ladder that is not
  ready, or stands still, is left out of the sum, and the others are compared without it;
- an error that repeats: the same error in the log for the third time, numbers and ids aside;
- a restart: the run of a ladder begins again, the database has a newer run of a bot, or two runs began during the
  watch. So a bot that ended before its first report is noticed too.

One line for each change, a summary at the end. Reports that stay away are no stop rule, and neither is a ladder that is
not ready, because it has no price or could not begin, or one that stands still: without a connection to the exchange
the bot goes on reporting, but repeats the last cycle. Nothing was watched then. So the result is "fail" if the reports
or the new cycles of a ladder that was ready stay away for a minute, or for the last 15 seconds, if a ladder is not
ready at the end, or if there was none. It is also "fail" if the database was never read after the first report, and if
this tool or the bot has lost its connection to the message broker, even for a moment: an event can be missing then.
And it is "fail" if the newest run in the database did not begin after that line. Then the bot was started too early, or
the database is not the one of this bot, for example an old copy.

The last reason for a "fail" is a run that has sent no event at all, not even that an order was created. A bot that
reaches the message broker only at a later attempt, half a minute after its start, sends its reports then, but no events
in the whole run. Nobody would hear of an order that was refused. A bot that had no reason yet to place an order looks
the same, so watch it again when it has one.
"""

import asyncio
import contextlib
import json
import os
import re
import sys
import threading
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

# How the reason begins if the connector has not sent an order, see NonkycExchange._place_order_and_process_update.
HELD_BACK = ("Order creation blocked", "Order creation backed off")

BALANCE_TOLERANCE_USD = Decimal(1)
BALANCE_SECONDS = 150  # a fill reaches the books and the wallet at different times; a ladder itself waits 120 seconds
ERROR_REPEATS = 3
SILENCE_SECONDS = 60
STOPPED_WITHIN_SECONDS = 60  # the strategy stops a ladder with its manual_kill_switch on in the first cycles
LAST_SECONDS = 15  # the same at the end, when nobody waits for the minute to be over; a report comes every second
DATABASE_SECONDS = 15
DATABASE_WAIT = 10  # seconds that one look at the database may take
TICK_SECONDS = 1
RECONNECT_SECONDS = 5


class StopRules:
    """What the bot has reported, and which rules have fired. `now` is always a number of seconds that only grows."""

    def __init__(self, now, stopped=()):
        self.fired = []
        self.stopped = set(stopped)  # the ids of the ladders whose manual_kill_switch is on
        self.stopped_seen = set()
        self.has_a_stopped_one_that_runs = False
        self._stopped_cycles = {}  # when each of them was first seen, and its cycle
        self.reports = 0
        self._first_report_ms = None  # when the first one came, by the same clock as in the messages of the bot
        self.unreadable = 0
        self.was_silent = False
        self.was_a_ladder_idle = False
        self.was_disconnected = False
        self.was_database_read = False  # after the first report
        self.database_failed = False
        self.saw_the_beginning = False  # of the newest run in the database
        self._listening_since = None  # the time in ms, by the same clock as in the database
        self._is_connected = True  # this tool
        self._was_online = False  # the bot
        self._is_silent = False
        self._last_report = now
        self._ladders = {}  # the newest report with which each ladder was ready, by its id
        self._last_ready = {}  # when each ladder has finished a cycle and was ready, or was first seen
        self._cycles = {}  # which cycle that was: the time that the ladder has been running, as it says it
        self._not_ready = set()  # the ladders whose newest report says so
        self._idle = set()  # those that have not finished such a cycle for a minute
        self._elapsed = {}
        self._too_little_since = {}
        self._lowered = {}  # how often each ladder had lowered its books when it was first seen
        self._errors = Counter()
        self._run = None  # when the run began that is watched, in ms
        self._newest_run = None  # the same of the newest run in the database
        self._last_event = 0  # the time in seconds that the bot has given to its newest event

    @property
    def has_events(self):
        """Whether the newest run has sent an event. Then the bot sends them all, also one of a refused order."""
        return self._newest_run is not None and self._last_event >= self._newest_run // 1000

    @property
    def ladders(self):
        return len(self._last_ready)

    @property
    def ladders_not_ready(self):
        return len(self._not_ready)

    @staticmethod
    def _print(change):
        say(change, datetime.now(timezone.utc))

    def _fire(self, rule):
        if rule not in self.fired:
            self.fired.append(rule)
            self._print(f"STOP - {rule}")

    def connection(self, is_there):
        """Whether this tool is connected to the message broker, and gets the messages of the bot."""
        if is_there and self._listening_since is None:
            self._listening_since = int(time.time() * 1000)
            self._print("listening, the bot can be started now")
        elif is_there and not self._is_connected:
            self._print("connected to the message broker again")
        elif self._is_connected and not is_there:
            self.was_disconnected = True
            self._print("no connection to the message broker, events can be missing")
        self._is_connected = is_there

    def receive(self, kind, payload, now):
        """A message of the bot: a "performance" report, one of the "events", a "log" line, or one of the
        "status_updates"."""
        try:
            message = json.loads(payload)
            if kind == "log":
                self._log(message)
            elif kind == "events":
                self._event(message)
            elif kind == "status_updates":
                self._status(message)
            else:
                self._report(message, now)
        except (ValueError, KeyError, TypeError, AttributeError, InvalidOperation):
            self.unreadable += 1

    def _report(self, message, now):
        # What was missing until now was missing too long, also if nobody has looked in the meantime.
        self.look_for_silence(now)
        if not self.reports:
            self._first_report_ms = int(time.time() * 1000)
            self._print("first report")
        elif self._is_silent:
            self._print("the reports are back")
        self.reports += 1
        self._is_silent = False
        self._last_report = now
        for controller_id, report in message.items():
            info = report.get("custom_info") or {}  # empty before the first cycle and at the end of the bot
            if controller_id in self.stopped:
                self._note_stopped(controller_id, info, now)
                continue
            if info and info.get("strategy") != "range_inventory_ladder":
                continue
            self._note_whether_ready(controller_id, info, now)
            if not info:
                continue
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

    def _note_stopped(self, controller_id, info, now):
        """The strategy stops such a ladder in its first cycle. The report of that cycle, or an empty one, is repeated."""
        self.stopped_seen.add(controller_id)
        first, cycle = self._stopped_cycles.setdefault(controller_id, (now, info.get("session_elapsed_s")))
        if info.get("session_elapsed_s") != cycle:
            if now - first <= STOPPED_WITHIN_SECONDS:
                self._stopped_cycles[controller_id] = (first, info.get("session_elapsed_s"))
            elif not self.has_a_stopped_one_that_runs:
                self.has_a_stopped_one_that_runs = True
                self._print("a ladder that should be stopped goes on")

    def _note_whether_ready(self, controller_id, info, now):
        self._last_ready.setdefault(controller_id, now)
        if not info or info["market_data_ready"] != "True" or info["initialization_ready"] != "True":
            self._not_ready.add(controller_id)
            return
        cycle = info["session_elapsed_s"]
        if cycle == self._cycles.get(controller_id):
            return  # the bot has sent its last cycle once more
        self._cycles[controller_id] = cycle
        self._ladders[controller_id] = info
        self._last_ready[controller_id] = now
        self._not_ready.discard(controller_id)
        if controller_id in self._idle:
            self._idle.remove(controller_id)
            self._print("a ladder is ready again")

    def _compare_with_the_wallet(self, now):
        """Compare what the ladders that are ready own. The others would only add to it, so a shortage that is seen
        without them is real. But it is not over because a ladder that was part of the sum is not ready any more, or
        stands still: what it says about the wallet is old then."""
        owned, wallet, price, undecided = defaultdict(Decimal), {}, {}, set()
        for controller_id, info in self._ladders.items():
            base, quote = info["trading_pair"].split("-")
            for asset, kind, its_price in ((base, "base", Decimal(info["reference_price"])), (quote, "quote", 1)):
                key = (info["connector"], asset)
                if controller_id in self._not_ready or controller_id in self._idle:
                    undecided.add(key)
                    continue
                owned[key] += Decimal(info[f"managed_{kind}_total"])
                wallet[key], price[key] = Decimal(info[f"total_{kind}_balance"]), its_price
        for key in owned:
            if (owned[key] - wallet[key]) * price[key] > BALANCE_TOLERANCE_USD:
                if now - self._too_little_since.setdefault(key, now) >= BALANCE_SECONDS:
                    self._fire(BALANCE)
            elif key not in undecided:
                self._too_little_since.pop(key, None)

    def _event(self, message):
        # The database does not have an order that was refused at once, because it was never created.
        if message["type"] == "OrderFailure":
            if not str(message["data"].get("error_message")).startswith(HELD_BACK):
                self._fire(REJECTED)
        self._last_event = max(self._last_event, message["timestamp"])

    def _status(self, message):
        # The bot says "online" each time that it has connected. If it does so again, the connection was lost, and what
        # the bot sent in that moment with it. The same is true if a report came before the time of this message,
        # because it came by an earlier connection. But the bot begins to report while it still connects. Those reports
        # wait, so they arrive after that time, although before this message.
        if (message["type"], message["msg"]) == ("availability", "online"):
            if self._was_online or (self.reports and self._first_report_ms < message["timestamp"]):
                self.was_disconnected = True
                self._print("the bot has connected to the message broker again, events can be missing")
            self._was_online = True

    def _log(self, message):
        if message["level_name"] in ("ERROR", "CRITICAL"):
            # Numbers, ids and times differ from one time to the next. The text is only compared, never printed.
            text = re.sub(r"[\w-]*\d[\w.:-]*", "#", str(message["msg"])[:500])
            self._errors[(message["logger_name"], text)] += 1
            if max(self._errors.values()) >= ERROR_REPEATS:
                self._fire(ERROR)

    def database(self, facts, has_reported=True):
        """What read_database has returned, None if the database cannot be read. `has_reported` tells whether there was
        a report before that look. If not, only the number of runs counts: the newest run can still be the one before
        this bot, and a bot that starts can be changing the database to a new form."""
        if facts is None:
            if has_reported:
                if not self.database_failed:
                    self._print("the database cannot be read")
                self.database_failed = True
            return
        newest_run, runs, ownerless, rejected = facts
        if runs > 1:
            self._fire(RESTART)
        if not has_reported:
            return
        self.was_database_read = True
        self._newest_run = newest_run
        self.saw_the_beginning = (
            newest_run is not None and self._listening_since is not None and newest_run >= self._listening_since)
        if self._run is None:
            self._run = newest_run or 0
        if (newest_run or 0) > self._run:
            self._fire(RESTART)
        if ownerless:
            self._fire(OWNERLESS)
        if rejected:
            self._fire(REJECTED)

    def look_for_silence(self, now, seconds=SILENCE_SECONDS):
        """Name what has been missing for so long. Before the first report, and before a ladder was ready for the first
        time, the bot can still be starting. The summary only counts what stopped after that."""
        if now - self._last_report >= seconds:
            if not self._is_silent:
                self._is_silent = True
                self.was_silent = self.reports > 0
                self._print("the reports stay away")
            return
        for controller_id, last_ready in self._last_ready.items():
            if now - last_ready >= seconds and controller_id not in self._idle:
                self._idle.add(controller_id)
                self.was_a_ladder_idle = self.was_a_ladder_idle or controller_id in self._ladders
                self._print("a ladder is not ready, or stands still")


def read_database(file, began_ms):
    """The start of the newest run in ms, the number of runs since the watch began, and since the newest run: the orders
    without a controller, and those that failed."""
    with reading(file, DATABASE_WAIT) as connection:
        newest_run = connection.execute(select(func.max(BotRun.started_ts_ms))).scalar()
        runs = connection.execute(
            select(func.count()).select_from(BotRun).where(BotRun.started_ts_ms >= began_ms)).scalar()
        since = began_ms if newest_run is None else newest_run
        ownerless = connection.execute(
            select(func.count()).select_from(Order)
            .where(Order.creation_timestamp >= since, or_(Order.controller_id.is_(None), Order.controller_id == ""))
        ).scalar()
        rejected = connection.execute(
            select(func.count()).select_from(OrderStatus)
            .where(OrderStatus.timestamp >= since, OrderStatus.status == "OrderFailure")).scalar()
    return newest_run, runs, ownerless, rejected


def is_named(instance, name):
    """Whether this is the bot that was deployed under the name. The API makes NAME-20261224-201530-123456-a1b2c3 of it."""
    return instance == name or re.fullmatch(re.escape(name) + r"-\d{8}-\d{6}(-\d{6}-[0-9a-f]{6})?", instance) is not None


async def _listen(rules, bot):
    """Hand every message of the bot to the rules, and connect again when the connection is lost."""
    followed = None
    while True:
        with contextlib.suppress(aiomqtt.MqttError):
            async with aiomqtt.Client(
                hostname=os.environ.get("BROKER_HOST", "127.0.0.1"), port=int(os.environ.get("BROKER_PORT", "1883")),
                username=os.environ.get("BROKER_USERNAME") or None, password=os.environ.get("BROKER_PASSWORD") or None,
            ) as client:
                for kind in ("performance", "events", "log", "status_updates"):
                    await client.subscribe(f"hbot/+/{kind}")
                rules.connection(True)
                async for message in client.messages:
                    _, instance, kind = str(message.topic).split("/", 2)
                    if followed is None and is_named(instance, bot):
                        followed = instance
                    if instance == followed:
                        rules.receive(kind, message.payload, time.monotonic())
        rules.connection(False)
        await asyncio.sleep(RECONNECT_SECONDS)


async def _read_in_time(file, began_ms):
    """What read_database returns, or an error if that takes too long. PostgreSQL itself ends a query that waits for a
    lock. Nobody ends one whose connection was lost, so nothing waits for its thread, not even the end of the tool."""
    loop = asyncio.get_running_loop()
    answer = loop.create_future()

    def read():
        try:
            finish, result = answer.set_result, read_database(file, began_ms)
        except Exception as error:
            finish, result = answer.set_exception, error
        with contextlib.suppress(RuntimeError):  # the watch is over, and its loop is closed
            loop.call_soon_threadsafe(lambda: answer.done() or finish(result))

    threading.Thread(target=read, daemon=True).start()
    try:
        return await asyncio.wait_for(answer, DATABASE_WAIT)
    except asyncio.TimeoutError:
        raise ToolError("the database does not answer") from None


async def _look_at_the_database(rules, database, began_ms):
    has_reported = rules.reports > 0  # the first report can come while the database is read
    try:
        facts = await _read_in_time(database, began_ms)
    except ToolError:
        facts = None
    rules.database(facts, has_reported)


async def _watch(rules, bot, seconds, database, began_ms):
    end = time.monotonic() + seconds
    next_look = 0.0
    is_over = had_reports = False
    listener = asyncio.create_task(_listen(rules, bot))
    try:
        while not is_over:
            await asyncio.sleep(TICK_SECONDS)
            is_over = time.monotonic() >= end
            if listener.done():
                listener.result()  # it only ends with an error
            rules.look_for_silence(time.monotonic(), LAST_SECONDS if is_over else SILENCE_SECONDS)
            # The first report brings a look of its own: it tells which run is the one that is watched. The last look is
            # at the end, or nobody would see what the database got since the one before.
            has_first_report = rules.reports > 0 and not had_reports
            if is_over or has_first_report or time.monotonic() >= next_look:
                had_reports = rules.reports > 0
                await _look_at_the_database(rules, database, began_ms)
                next_look = time.monotonic() + DATABASE_SECONDS
    finally:
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)


def _bot_name(text):
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", text):
        raise ValueError
    return text


def _ladders(text):
    if not 1 <= int(text) <= 99:
        raise ValueError
    return int(text)


def _minutes(text):
    if not 1 <= int(text) <= 240:
        raise ValueError
    return int(text)


def main(given=None):
    parser = tool_output.arguments("Watch the first cycles of a bot. It only reports, it stops nothing.")
    parser.add_argument("--bot", required=True, type=_bot_name, metavar="NAME", help="the instance_name that the bot is deployed with")
    parser.add_argument("--ladders", required=True, type=_ladders, metavar="N", help="how many ladders were deployed, 1 to 99")
    parser.add_argument("--stopped", action="append", default=[], type=_bot_name, metavar="ID",
                        help="the id of a ladder whose manual_kill_switch is on; it does not count as one of --ladders")
    parser.add_argument("--minutes", type=_minutes, default=30, help="how long to watch, 1 to 240 (default: 30)")
    add_argument(parser)
    options = parser.parse_args(given)

    began_ms = int(time.time() * 1000)
    asyncio.run(_read_in_time(options.database, began_ms))  # a wrong file or address is an error now, not in a minute
    begin = time.monotonic()
    rules = StopRules(begin, options.stopped)
    try:
        asyncio.run(_watch(rules, options.bot, options.minutes * 60, options.database, began_ms))
        was_complete = True
    except KeyboardInterrupt:
        was_complete = False

    say("summary: minutes that were watched", int((time.monotonic() - begin) / 60))
    say("summary: watched until the end", was_complete)
    say("summary: reports", rules.reports)
    say("summary: messages that could not be read", rules.unreadable)
    say("summary: ladders", rules.ladders)
    say("summary: ladders that were deployed", options.ladders)
    say("summary: stopped ladders", len(rules.stopped_seen))
    say("summary: stopped ladders that were named", len(rules.stopped))
    say("summary: a ladder that should be stopped goes on", rules.has_a_stopped_one_that_runs)
    say("summary: ladders that are not ready at the end", rules.ladders_not_ready)
    say("summary: a ladder that was ready stayed away for a time", rules.was_a_ladder_idle)
    say("summary: reports stayed away for a time", rules.was_silent)
    say("summary: a connection to the message broker was lost", rules.was_disconnected)
    was_database_seen = rules.was_database_read and not rules.database_failed
    say("summary: the database could always be read after the first report", was_database_seen)
    say("summary: the newest run in the database began while this tool was listening", rules.saw_the_beginning)
    say("summary: that run has sent events of its orders", rules.has_events)
    for rule in STOP_RULES:
        say(f"summary: STOP - {rule}", rule in rules.fired)
    return bool(
        was_complete and rules.ladders == options.ladders and not rules.ladders_not_ready and was_database_seen
        and rules.saw_the_beginning
        and rules.has_events and rules.stopped_seen == rules.stopped and not rules.has_a_stopped_one_that_runs
        and not (rules.fired or rules.unreadable or rules.was_silent or rules.was_a_ladder_idle
                 or rules.was_disconnected))


if __name__ == "__main__":
    sys.exit(tool_output.run(main))
