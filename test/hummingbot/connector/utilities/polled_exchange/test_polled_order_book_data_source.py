"""The prices of a connector that only asks: how they get into the order books, and that an old one never stays there."""

import asyncio
import math
import unittest
from decimal import Decimal
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import (
    PlainExchangeTestCase,
    PlainPolledExchange,
)
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect
from types import SimpleNamespace
from unittest.mock import AsyncMock

from hummingbot.connector.exchange.paper_trade.paper_trade_exchange import PaperTradeExchange
from hummingbot.connector.utilities.polled_exchange import (
    polled_constants as CONSTANTS,
    polled_exchange_base,
    polled_order_book_data_source,
)
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAnswerIncompleteError
from hummingbot.connector.utilities.polled_exchange.polled_order_book_data_source import (
    PolledBook,
    PolledOrderBook,
    PolledOrderBookDataSource,
)
from hummingbot.core.data_type.common import PriceType
from hummingbot.core.data_type.order_book_message import OrderBookMessageType


def a_book(bid="100", ask="101", bid_amount="1", ask_amount="1", **kwargs):
    return PolledBook(
        bids=[(Decimal(bid), Decimal(bid_amount))], asks=[(Decimal(ask), Decimal(ask_amount))], **kwargs)


class TestWhichBookIsGood(unittest.TestCase):
    def test_a_book_needs_two_sides_with_real_numbers(self):
        for book in (a_book(), a_book(bid="101")):
            self.assertTrue(book.is_good, book)
        for book in (
            PolledBook(bids=[], asks=a_book().asks), PolledBook(bids=a_book().bids, asks=[]), a_book(bid="0"),
            a_book(ask="-1"), a_book(bid="NaN"), a_book(ask="Infinity"), a_book(bid_amount="0"), a_book(ask_amount="NaN"),
            a_book(bid="101.01"),
        ):
            self.assertFalse(book.is_good, book)

    def test_the_price_is_the_last_one_or_else_the_middle(self):
        self.assertEqual(Decimal("100.75"), a_book(last_price=Decimal("100.75")).price)
        for unusable in (None, Decimal(0), Decimal("NaN")):
            self.assertEqual(Decimal("100.5"), a_book(last_price=unusable).price)

    def test_the_best_prices_are_found_in_any_order(self):
        one = Decimal(1)
        book = PolledBook(
            bids=[(Decimal(98), one), (Decimal(100), one)], asks=[(Decimal(105), one), (Decimal(102), one)])
        self.assertTrue(book.is_good)
        self.assertEqual(Decimal(101), book.price)


class TestTheAgeOfAQuote(PlainExchangeTestCase):
    """The test moves the time that passes and the clock of this computer. The exchange counts its seconds from START."""

    START = 1_700_000_000.0
    HOUR = 3600

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.source = self.connector.order_book_tracker.data_source
        self.passed = 0.0
        self.clock_is_ahead_by = 0
        self.may_answer = None  # an answer waits for this event, if there is one
        clock = SimpleNamespace(
            monotonic=lambda: 5000 + self.passed, time=lambda: self.START + self.passed + self.clock_is_ahead_by)
        for module in (polled_exchange_base, polled_order_book_data_source):
            self.patch(module, "time", clock)
        for asker in (self.connector, self.source):
            self.patch(asker, "_time", clock.time)
        self.patch(self.connector, "_request_quotes", self.request_quotes)

    async def request_quotes(self, trading_pairs):
        price, exchange_time, took = self.given
        if self.may_answer is not None:
            await self.may_answer.wait()
        self.passed += took
        return {self.PAIR: a_book(
            bid=price, ask=price, exchange_time=None if exchange_time is None else self.START + exchange_time)}

    @property
    def quote(self):
        """The one in use."""
        return self.connector._last_good_quote(self.PAIR)

    async def answer(self, price, exchange_time=None, took=0):
        """One request and its answer. Gives the quote that is in use then."""
        self.given = price, exchange_time, took
        await self.connector._update_quotes([self.PAIR])
        return self.quote

    def assert_quote(self, price, age):
        self.assertEqual((price, age), (self.quote.book.price, self.quote.age))

    async def test_the_age_counts_from_the_moment_the_request_was_sent(self):
        quote = await self.answer(100, exchange_time=0, took=4)
        self.assertEqual(4, quote.age)
        self.passed += CONSTANTS.PRICE_MAX_AGE - 4
        self.assertFalse(quote.is_old)
        self.passed += 0.5
        self.assertTrue(quote.is_old)

    async def test_a_clock_that_is_set_back_or_forward_by_an_hour_changes_no_age(self):
        for change in (-self.HOUR, self.HOUR):
            for has_time in (True, False):
                with self.subTest(change=change, has_time=has_time):
                    self.clock_is_ahead_by = 0
                    quote = await self.answer(100, self.passed if has_time else None)
                    self.passed += 10
                    self.clock_is_ahead_by = change
                    self.assertEqual((10, False), (quote.age, quote.is_old))
                    # With the wrong clock the next answer is as good, and gets too old after the same time.
                    await self.answer(101, self.passed if has_time else None)
                    self.assert_quote(101, age=0)
                    self.passed += CONSTANTS.PRICE_MAX_AGE
                    self.assertFalse(self.quote.is_old)
                    self.passed += 0.5
                    self.assertTrue(self.quote.is_old)

    async def test_the_time_of_the_exchange_is_not_compared_with_the_clock_of_this_computer(self):
        for exchange_time in (-self.HOUR, 0, self.HOUR):
            with self.subTest(exchange_time=exchange_time):
                await self.answer(200 + exchange_time / self.HOUR, exchange_time)
                self.assert_quote(200 + exchange_time / self.HOUR, age=0)

    async def test_an_answer_with_an_older_time_neither_replaces_the_quote_nor_makes_it_younger(self):
        used = await self.answer(100, exchange_time=0)
        for _ in range(4):
            self.passed += 5
            self.assertIs(used, await self.answer(200, exchange_time=-0.5))
            self.assertEqual(self.passed, used.age)
        # Too old by now. The older prices do not take its place, whoever asks.
        self.assertTrue(used.is_old)
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.connector._get_last_traded_price(self.PAIR)
        self.assertEqual([], list((await self.source.get_new_order_book(self.PAIR)).bid_entries()))
        self.assertIs(used, self.quote)
        await self.answer(300, exchange_time=0.5)
        self.assert_quote(300, age=0)

    async def test_the_same_time_again_makes_the_quote_younger(self):
        await self.answer(100, exchange_time=0)
        for _ in range(int(self.HOUR / 5)):  # a quiet market is no outage
            self.passed += 5
            self.assertEqual(5, self.quote.age)
            await self.answer(100, exchange_time=0)
            self.assert_quote(100, age=0)

    async def test_an_answer_without_a_time_is_taken_and_so_is_one_with_a_time_after_it(self):
        await self.answer(100, exchange_time=0)
        for no_time in (None, math.nan):
            with self.subTest(no_time=no_time):
                self.passed += 5
                await self.answer(101, exchange_time=no_time)
                self.assert_quote(101, age=0)
                self.passed += 5
                # Only the quote in use counts, not the one before it.
                await self.answer(102, exchange_time=-1)
                self.assert_quote(102, age=0)

    async def start_slow_request(self, price, exchange_time):
        """Gives the request, and the event that lets its answer come. A later request is answered at once."""
        self.given, self.may_answer = (price, exchange_time, 0), asyncio.Event()
        request = asyncio.ensure_future(self.connector._update_quotes([self.PAIR]))
        await asyncio.sleep(0.01)  # now it waits for its answer
        may_answer, self.may_answer = self.may_answer, None
        return request, may_answer

    async def test_an_answer_that_arrives_after_the_one_to_a_later_request_is_dropped(self):
        # Also if the exchange calls its prices newer, and if the clock gives both requests the same time.
        for passed in (2, 0):
            for slow_time, later_time in ((None, None), (0, 0), (1, 0), (1, None)):
                with self.subTest(passed=passed, slow_time=slow_time, later_time=later_time):
                    self.connector._last_quotes.clear()
                    request, may_answer = await self.start_slow_request(100, slow_time)
                    self.passed += passed
                    later = await self.answer(200, later_time)
                    may_answer.set()
                    await request
                    self.assertIs(later, self.quote)
                    self.assert_quote(200, age=0)

    async def test_a_slow_answer_counts_with_its_own_age_if_the_later_one_had_no_good_price(self):
        request, may_answer = await self.start_slow_request(100, 0)
        self.passed += 2
        self.assertIsNone(await self.answer(0, 2))
        may_answer.set()
        await request
        self.assert_quote(100, age=2)


class TestListening(PlainExchangeTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 0.05)
        self.source = self.connector.order_book_tracker.data_source
        self.output = asyncio.Queue()
        self.listener = None

    async def asyncTearDown(self):
        if self.listener is not None:
            self.listener.cancel()
            await asyncio.gather(self.listener, return_exceptions=True)
        await super().asyncTearDown()

    def listen(self):
        self.listener = asyncio.ensure_future(
            self.source.listen_for_order_book_snapshots(asyncio.get_running_loop(), self.output))

    async def next_message(self, trading_pair=None):
        """The next one for this pair. The ones for the other pair are dropped."""
        while True:
            message = await asyncio.wait_for(self.output.get(), timeout=20)
            if message.trading_pair == (trading_pair or self.PAIR):
                return message

    async def message_that(self, condition, trading_pair=None):
        while True:
            message = await self.next_message(trading_pair)
            if condition(message):
                return message

    def moments_of_requests(self):
        return [
            moment for moment, request in zip(self.stand_in.moments, self.stand_in.requests)
            if request.path == PlainDialect.QUOTES_PATH]

    async def test_each_poll_is_one_request_and_gives_a_snapshot_of_each_pair(self):
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 0.5)  # after the third poll there is time to look
        self.listen()
        messages = [await asyncio.wait_for(self.output.get(), timeout=20) for _ in range(6)]
        self.assertEqual([self.PAIR, self.OTHER_PAIR] * 3, [message.trading_pair for message in messages])
        self.assertEqual({OrderBookMessageType.SNAPSHOT}, {message.type for message in messages})
        self.assertEqual([(100.0, 1.0)], [(row.price, row.amount) for row in messages[4].bids])
        self.assertEqual([(6.0, 1.0)], [(row.price, row.amount) for row in messages[5].asks])
        self.assertEqual(
            [f"{self.PAIR},{self.OTHER_PAIR}"] * 3,
            [request.parameters["pairs"] for request in self.stand_in.requests_for(PlainDialect.QUOTES_PATH)])

    async def test_each_new_quote_has_a_higher_update_id(self):
        self.listen()
        ids = [(await self.next_message()).update_id for _ in range(5)]
        self.assertEqual(sorted(set(ids)), ids)

    async def test_the_time_between_two_polls_is_the_interval_of_the_connector(self):
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 0.5)
        self.listen()
        await self.until(lambda: len(self.moments_of_requests()) >= 6)
        # Without the first one, which had to wait for the list of the pairs.
        moments = self.moments_of_requests()[1:]
        mean = (moments[-1] - moments[0]) / (len(moments) - 1)
        self.assertGreater(mean, 0.45)
        self.assertLess(mean, 0.75)

    async def test_a_request_that_never_answers_does_not_stop_later_quotes(self):
        self.patch(CONSTANTS, "QUOTE_REQUEST_TIMEOUT", 0.5)
        self.listen()
        await self.next_message()
        self.stand_in.drop_next_request(PlainDialect.QUOTES_PATH)
        await self.until(lambda: not self.stand_in._faults)
        asked = len(self.moments_of_requests())
        self.stand_in.set_quote(self.PAIR, 200, 201)
        message = await self.message_that(lambda message: message.bids and message.bids[0].price == 200)
        self.assertEqual(201, message.asks[0].price)
        dropped, following = self.moments_of_requests()[asked - 1:asked + 1]
        self.assertGreater(following - dropped, 0.4)
        self.assertLess(following - dropped, 1.5)

    async def test_an_error_does_not_stop_later_quotes_and_is_logged_once(self):
        with self.assertLogs(self.source.logger(), level="WARNING") as logs:
            for _ in range(4):
                self.stand_in.refuse_next(PlainDialect.QUOTES_PATH, 503, "BUSY")
            self.listen()
            await self.message_that(lambda message: message.bids)
        self.assertEqual(1, sum("could not be read" in line for line in logs.output), logs.output)
        self.assertIn("HTTP 503", logs.output[0])
        for secret in self.stand_in.secrets():
            self.assertNotIn(secret, "\n".join(logs.output))

    async def test_a_quote_that_is_too_old_empties_the_book(self):
        self.patch(CONSTANTS, "PRICE_MAX_AGE", 1.0)
        self.listen()
        await self.next_message()
        del self.stand_in.quotes[self.PAIR]
        while not self.output.empty():
            self.output.get_nowait()
        shown = []
        while (message := await self.next_message()).bids:
            shown.append(message)
        self.assertEqual([], message.asks)
        self.assertGreater(self.connector._last_good_quote(self.PAIR).age, 1.0)
        # One missed poll is no reason. The old quote is shown for as long as it is good, and never as a newer one.
        self.assertGreater(len(shown), 1)
        self.assertAlmostEqual(shown[0].timestamp, shown[-1].timestamp, delta=0.2)
        # A controller takes each new id for a sign that the market data is alive.
        self.assertEqual(shown[-1].update_id, message.update_id)
        self.assertEqual(message.update_id, (await self.next_message()).update_id)
        # The other pair is not touched.
        self.assertTrue((await self.next_message(self.OTHER_PAIR)).bids)

    async def test_a_price_gets_too_old_also_while_an_answer_is_awaited(self):
        self.patch(CONSTANTS, "PRICE_MAX_AGE", 1.0)
        self.patch(CONSTANTS, "QUOTE_REQUEST_TIMEOUT", 3.0)
        self.patch(PolledOrderBookDataSource, "AGE_CHECK_INTERVAL", 0.05)
        self.listen()
        await self.next_message()
        self.stand_in.drop_next_request(PlainDialect.QUOTES_PATH)
        await self.until(lambda: not self.stand_in._faults)
        asked = len(self.moments_of_requests())
        message = await self.message_that(lambda message: not message.bids)
        self.assertEqual([], message.asks)
        age = self.connector._last_good_quote(self.PAIR).age
        self.assertGreater(age, 1.0)
        self.assertLess(age, 2.0)
        # One empty snapshot is enough, and the request that is under way keeps its whole time.
        await asyncio.sleep(0.3)
        rest = [self.output.get_nowait().trading_pair for _ in range(self.output.qsize())]
        self.assertNotIn(self.PAIR, rest)
        self.assertEqual({self.PAIR: (None, None), self.OTHER_PAIR: (None, None)}, self.source._shown)
        self.assertEqual(asked, len(self.moments_of_requests()))
        await self.message_that(lambda message: message.bids)
        dropped, following = self.moments_of_requests()[asked - 1:asked + 1]
        self.assertGreater(following - dropped, 2.5)

    async def test_a_newer_quote_gets_into_the_book_also_while_an_answer_is_awaited(self):
        self.patch(PolledOrderBookDataSource, "AGE_CHECK_INTERVAL", 0.05)
        self.listen()
        await self.next_message()
        self.stand_in.drop_next_request(PlainDialect.QUOTES_PATH)
        await self.until(lambda: not self.stand_in._faults)
        asked = len(self.moments_of_requests())
        self.stand_in.set_quote(self.PAIR, 200, 201)
        await self.connector._update_quotes([self.PAIR])
        await self.message_that(lambda message: message.bids and message.bids[0].price == 200)
        self.assertEqual(asked + 1, len(self.moments_of_requests()))  # the poll still waits

    async def test_what_waited_in_the_queue_before_a_start_is_dropped(self):
        self.output.put_nowait("a snapshot from before the last stop")
        self.listen()
        # The tracker reads its queue only after the listener has begun. So this does not read it earlier either.
        await self.until(lambda: self.moments_of_requests())
        first = await asyncio.wait_for(self.output.get(), timeout=20)
        self.assertNotIsInstance(first, str)
        self.assertEqual(self.PAIR, first.trading_pair)

    async def test_a_listener_that_ends_late_takes_nothing_from_the_next_one(self):
        self.listen()
        await self.next_message()
        before, its_check = self.listener, self.source._age_check
        self.listen()
        await self.until(lambda: self.source._age_check is not its_check)
        before.cancel()
        await asyncio.gather(before, return_exceptions=True)
        self.stand_in.set_quote(self.PAIR, 200, 201)
        await self.message_that(lambda message: message.bids and message.bids[0].price == 200)

    async def test_a_pair_without_any_quote_gets_empty_snapshots(self):
        del self.stand_in.quotes[self.PAIR]
        self.listen()
        for _ in range(3):
            message = await self.next_message()
            self.assertEqual(([], [], 0), (message.bids, message.asks, message.update_id))
        # What the exchange says about their time does not make these prices old.
        self.stand_in.set_quote(self.PAIR, 100, 101, age_seconds=3600)
        await self.message_that(lambda message: message.bids)

    async def test_a_book_that_is_not_good_does_not_replace_the_last_one(self):
        await self.connector._update_quotes([self.PAIR])
        self.stand_in.set_quote(self.PAIR, 102, 101)
        await self.connector._update_quotes([self.PAIR])
        self.assertEqual(Decimal("100.5"), self.connector._last_good_quote(self.PAIR).book.price)

    async def test_nothing_else_is_listened_to(self):
        loop, output = asyncio.get_running_loop(), asyncio.Queue()
        waiting = [asyncio.ensure_future(listener) for listener in (
            self.source.listen_for_subscriptions(), self.source.listen_for_order_book_diffs(loop, output),
            self.source.listen_for_trades(loop, output))]
        await asyncio.sleep(0.1)
        self.assertEqual([False] * 3, [task.done() for task in waiting])
        for task in waiting:
            task.cancel()
        results = await asyncio.gather(*waiting, return_exceptions=True)
        self.assertEqual([asyncio.CancelledError] * 3, [type(result) for result in results])
        self.assertTrue(output.empty())
        self.assertEqual([], self.stand_in.requests)
        self.assertFalse(self.source.is_connected)

    async def test_subscribing_only_changes_the_list_of_pairs(self):
        self.assertTrue(await self.source.unsubscribe_from_trading_pair(self.PAIR))
        self.assertEqual([self.OTHER_PAIR], self.source._trading_pairs)
        self.assertTrue(await self.source.subscribe_to_trading_pair(self.PAIR))
        self.assertTrue(await self.source.subscribe_to_trading_pair(self.PAIR))
        self.assertEqual([self.OTHER_PAIR, self.PAIR], self.source._trading_pairs)
        self.assertEqual([], self.stand_in.requests)
        await self.source.unsubscribe_from_trading_pair(self.OTHER_PAIR)
        self.listen()
        await self.next_message()
        self.assertEqual({"pairs": self.PAIR}, self.stand_in.requests_for(PlainDialect.QUOTES_PATH)[0].parameters)


class TestLastTradedPrices(PlainExchangeTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.source = self.connector.order_book_tracker.data_source

    async def test_each_pair_that_is_asked_for_gets_a_row_and_nothing_is_requested(self):
        pairs = [self.PAIR, self.OTHER_PAIR, "UNKNOWN-USD"]
        prices = await self.source.get_last_traded_prices(trading_pairs=pairs, domain="")
        self.assertEqual(pairs, list(prices))
        self.assertTrue(all(math.isnan(price) for price in prices.values()))
        self.assertEqual([], self.stand_in.requests)

        await self.connector._update_quotes([self.PAIR, self.OTHER_PAIR])
        asked = len(self.stand_in.requests)
        prices = await self.source.get_last_traded_prices(trading_pairs=pairs)
        self.assertEqual(pairs, list(prices))
        self.assertEqual(5.25, prices[self.OTHER_PAIR])
        # The exchange gave no last price for this one. The middle of bid and ask is no trade.
        self.assertTrue(math.isnan(prices[self.PAIR]))
        self.assertTrue(math.isnan(prices["UNKNOWN-USD"]))
        self.assertEqual(asked, len(self.stand_in.requests))

    async def test_the_last_price_of_an_old_quote_is_not_known(self):
        self.patch(CONSTANTS, "PRICE_MAX_AGE", 1.0)
        await self.connector._update_quotes([self.OTHER_PAIR])
        self.assertEqual({self.OTHER_PAIR: 5.25}, await self.source.get_last_traded_prices([self.OTHER_PAIR]))
        await asyncio.sleep(1.1)
        self.assertTrue(math.isnan((await self.source.get_last_traded_prices([self.OTHER_PAIR]))[self.OTHER_PAIR]))

    async def test_the_loop_of_the_tracker_does_not_spin(self):
        ask = self.patch(
            self.source, "get_last_traded_prices", AsyncMock(wraps=self.source.get_last_traded_prices))
        await self.start_until_ready()
        await self.until(lambda: ask.await_count)
        await asyncio.sleep(0.3)
        self.assertLessEqual(ask.await_count, 2)
        self.assertEqual(5.25, self.connector.get_order_book(self.OTHER_PAIR).last_trade_price)


class TestOrderBooks(PlainExchangeTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 0.05)
        self.patch(CONSTANTS, "QUOTE_REQUEST_TIMEOUT", 0.3)

    def ask_price(self, trading_pair=None):
        return self.connector.get_price(trading_pair or self.PAIR, True)

    def last_trade_price(self):
        """Only the other pair has one."""
        return self.connector.get_price_by_type(self.OTHER_PAIR, PriceType.LastTrade)

    def assert_is_empty(self, order_book):
        self.assertEqual([True, True], [side.empty for side in order_book.snapshot])
        self.assertTrue(math.isnan(order_book.last_trade_price))

    async def prices_everywhere(self):
        """Of the other pair: the last price from each place that gives one, then the bid and ask price from each book."""
        source, pair = self.connector.order_book_tracker.data_source, self.OTHER_PAIR
        last_price = await self.connector._get_last_traded_price(pair)
        separate = await source.get_new_order_book(pair)
        return [
            last_price, (await source.get_last_traded_prices([pair]))[pair], separate.last_trade_price,
            float(self.last_trade_price()), separate.get_price(False), separate.get_price(True),
            self.connector.get_price(pair, False), self.ask_price(pair)]

    async def hold_a_poll(self):
        """The next poll has its answer from the exchange, but gives it back only after the event that this returns."""
        request_quotes, has_answer, may_go_on = self.connector._request_quotes, asyncio.Event(), asyncio.Event()

        async def slow_quotes(trading_pairs):
            answer = await request_quotes(trading_pairs)
            if not has_answer.is_set():
                has_answer.set()
                await may_go_on.wait()
            return answer

        self.patch(self.connector, "_request_quotes", slow_quotes)
        await has_answer.wait()
        return may_go_on

    async def test_no_read_gives_a_price_that_has_become_too_old_since_the_last_check(self):
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 60)
        self.patch(PolledOrderBookDataSource, "AGE_CHECK_INTERVAL", 60)
        await self.start_until_ready()
        await self.until(lambda: self.ask_price(self.OTHER_PAIR) == 6)
        ends_at = self.connector._last_good_quote(self.OTHER_PAIR).asked_at + CONSTANTS.PRICE_MAX_AGE
        clock = self.patch(polled_order_book_data_source, "time")
        for name, read in (
            ("get_price", lambda: self.ask_price(self.OTHER_PAIR)),
            ("get_mid_price", lambda: self.connector.get_mid_price(self.OTHER_PAIR)),
            ("get_price_by_type", self.last_trade_price),
            ("get_vwap_for_volume",
             lambda: self.connector.get_vwap_for_volume(self.OTHER_PAIR, True, Decimal("0.5")).result_price),
            ("get_order_book", lambda: Decimal(self.connector.get_order_book(self.OTHER_PAIR).last_trade_price)),
        ):
            with self.subTest(name):
                # Nothing else can run in between. So each time this read is the first one that comes too late.
                clock.monotonic.return_value = ends_at - 0.001
                self.assertFalse(read().is_nan())
                clock.monotonic.return_value = ends_at + 0.001
                self.assertTrue(read().is_nan())

    async def test_a_book_that_somebody_holds_gives_no_price_that_has_become_too_old(self):
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 60)
        self.patch(PolledOrderBookDataSource, "AGE_CHECK_INTERVAL", 60)
        await self.start_until_ready()
        await self.until(lambda: self.ask_price(self.OTHER_PAIR) == 6)
        separate = await self.connector.order_book_tracker.data_source.get_new_order_book(self.OTHER_PAIR)
        held = self.connector.get_order_book(self.OTHER_PAIR)
        self.assertIsNot(held, separate)
        ends_at = self.connector._last_good_quote(self.OTHER_PAIR).asked_at + CONSTANTS.PRICE_MAX_AGE
        clock = self.patch(polled_order_book_data_source, "time")
        for name, book in (("the one of the tracker", held), ("a separate one", separate)):
            with self.subTest(name):
                # Nobody asks the connector for the book in between, and nothing else can run. So nothing has emptied it.
                clock.monotonic.return_value = ends_at - 0.001
                self.assertEqual((5.25, 5, 6), (book.last_trade_price, book.get_price(False), book.get_price(True)))
                self.assertEqual([5], [row.price for row in book.bid_entries()])
                self.assertEqual(6, book.get_vwap_for_volume(True, 0.5).result_price)
                clock.monotonic.return_value = ends_at + 0.001
                self.assert_is_empty(book)
                self.assertTrue(math.isnan(book.get_vwap_for_volume(True, 0.5).result_price))
                for is_buy in (True, False):
                    with self.assertRaises(EnvironmentError):
                        book.get_price(is_buy)

    async def test_paper_trading_reads_no_price_that_has_become_too_old_since_the_last_check(self):
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 60)
        self.patch(PolledOrderBookDataSource, "AGE_CHECK_INTERVAL", 60)
        paper = PaperTradeExchange(self.connector.order_book_tracker, PlainPolledExchange, "plain_polled")
        pair = self.OTHER_PAIR
        await paper.start_network()
        await self.until(lambda: paper.ready and paper.get_price(pair, True) == 6)
        ends_at = self.connector._last_good_quote(pair).asked_at + CONSTANTS.PRICE_MAX_AGE
        clock = self.patch(polled_order_book_data_source, "time")
        for name, read in (
            ("get_price", lambda: paper.get_price(pair, True)),
            ("get_mid_price", lambda: paper.get_mid_price(pair)),
            ("get_price_by_type", lambda: paper.get_price_by_type(pair, PriceType.LastTrade)),
            ("get_vwap_for_volume", lambda: paper.get_vwap_for_volume(pair, True, Decimal("0.5")).result_price),
            ("get_order_book", lambda: Decimal(paper.get_order_book(pair).last_trade_price)),
            ("order_books", lambda: Decimal(paper.order_books[pair].last_trade_price)),
            ("snapshot", lambda: Decimal(float(paper.order_book_tracker.snapshot[pair][1].price.max()))),
        ):
            with self.subTest(name):
                clock.monotonic.return_value = ends_at - 0.001
                self.assertFalse(read().is_nan())
                clock.monotonic.return_value = ends_at + 0.001
                self.assertTrue(read().is_nan())

    async def test_a_book_of_paper_trading_is_emptied_when_its_price_becomes_too_old(self):
        """This book does not know how old its price is. So it is emptied then, and not only at the next check."""
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 60)
        self.patch(PolledOrderBookDataSource, "AGE_CHECK_INTERVAL", 60)
        self.patch(CONSTANTS, "PRICE_MAX_AGE", 2.0)
        paper = PaperTradeExchange(self.connector.order_book_tracker, PlainPolledExchange, "plain_polled")
        await paper.start_network()
        await self.until(lambda: paper.ready and paper.get_price(self.OTHER_PAIR, True) == 6)
        book = paper.get_order_book(self.OTHER_PAIR)  # asking for it again would be another look at it
        quote = self.connector._last_good_quote(self.OTHER_PAIR)
        await self.until(lambda: book.snapshot[1].empty, seconds=5)
        self.assertTrue(math.isnan(book.last_trade_price))
        self.assertIs(quote, self.connector._last_good_quote(self.OTHER_PAIR))
        self.assertGreater(quote.age, 2.0)
        self.assertLess(quote.age, 2.5)

    async def test_a_failed_network_check_empties_the_books(self):
        self.connector.check_network_interval = 0.05
        self.connector.check_network_timeout = 20.0
        checks = asyncio.ensure_future(self.connector._check_network_loop())
        try:
            await self.until(lambda: self.connector.order_book_tracker.ready)
            await self.one_status_pass()
            await self.until(lambda: self.connector.ready and self.last_trade_price() == Decimal("5.25"))
            self.assertEqual(101, self.ask_price())
            self.stand_in.stop()
            await self.until(lambda: not self.connector.ready)
            # The network is stopped, and nobody asks for prices or looks at their age. They are young, but gone.
            self.assertFalse(self.connector._last_good_quote(self.PAIR).is_old)
            for _ in range(3):
                self.assertTrue(self.ask_price().is_nan())
                self.assertTrue(self.connector.get_mid_price(self.OTHER_PAIR).is_nan())
                self.assertTrue(self.last_trade_price().is_nan())
                await asyncio.sleep(0.05)
            self.stand_in.set_quote(self.PAIR, 110, 111)
            self.stand_in.start()
            await self.until(lambda: self.connector.order_book_tracker.ready and self.ask_price() == 111)
        finally:
            checks.cancel()
            await asyncio.gather(checks, return_exceptions=True)

    async def test_an_older_snapshot_in_the_queue_does_not_replace_the_first_book(self):
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 60)  # no later poll repairs it
        del self.stand_in.quotes[self.OTHER_PAIR]
        may_go_on = self.hold_the_start()
        tracker = self.connector.order_book_tracker
        await self.connector.start_network()
        # The first pair has its book, and the first poll found no price for the other one.
        await self.until(lambda: self.PAIR in tracker.order_books and self.connector.trading_rules)
        await self.until(lambda: tracker.data_source._shown.get(self.OTHER_PAIR) == (None, None))
        self.stand_in.set_quote(self.OTHER_PAIR, 5, 6)
        may_go_on.set()
        await self.until(lambda: tracker.ready and tracker._order_book_snapshot_stream.empty())
        await asyncio.sleep(0.1)
        self.assertEqual(6, self.ask_price(self.OTHER_PAIR))

    async def test_a_book_is_up_to_date_also_before_the_other_pairs_have_theirs(self):
        may_go_on = self.hold_the_start()
        tracker = self.connector.order_book_tracker
        await self.connector.start_network()
        await self.until(lambda: self.PAIR in tracker.order_books and self.connector.trading_rules)
        await self.until(lambda: self.ask_price() == 101)
        self.stand_in.set_quote(self.PAIR, 200, 201)
        await self.until(lambda: self.ask_price() == 201)
        self.assertFalse(tracker.ready)
        may_go_on.set()
        await self.until(lambda: tracker.ready and tracker._order_book_snapshot_stream.empty())
        self.assertEqual(201, self.ask_price())

    async def test_a_price_that_is_asked_for_replaces_the_one_in_the_book_that_is_too_old(self):
        self.patch(CONSTANTS, "PRICE_MAX_AGE", 1.0)
        self.patch(CONSTANTS, "QUOTE_REQUEST_TIMEOUT", 5.0)
        self.patch(PolledOrderBookDataSource, "AGE_CHECK_INTERVAL", 60)  # nothing else looks at the book in time
        await self.start_until_ready()
        await self.until(lambda: self.ask_price() == 101)
        book = self.connector.get_order_book(self.PAIR)  # asking for it again would be another look at it
        self.stand_in.drop_next_request(PlainDialect.QUOTES_PATH)
        await self.until(lambda: not self.stand_in._faults)
        asked = len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH))
        self.stand_in.set_quote(self.PAIR, 200, 201)
        await self.until(lambda: self.connector._last_good_quote(self.PAIR).is_old)
        self.assertEqual(200.5, await self.connector._get_last_traded_price(self.PAIR))
        self.assertEqual(201, book.get_price(True))
        self.assertEqual(asked + 1, len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH)))  # the poll still waits

    async def test_a_second_book_of_a_pair_does_not_hide_that_the_first_one_is_too_old(self):
        self.patch(CONSTANTS, "PRICE_MAX_AGE", 1.0)
        self.patch(CONSTANTS, "QUOTE_REQUEST_TIMEOUT", 5.0)
        self.patch(PolledOrderBookDataSource, "AGE_CHECK_INTERVAL", 60)  # nothing else looks at the book in time
        await self.start_until_ready()
        await self.until(lambda: self.ask_price() == 101)
        first = self.connector.get_order_book(self.PAIR)
        self.stand_in.drop_next_request(PlainDialect.QUOTES_PATH)
        await self.until(lambda: not self.stand_in._faults)
        asked = len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH))
        self.stand_in.set_quote(self.PAIR, 200, 201)
        await self.until(lambda: self.connector._last_good_quote(self.PAIR).is_old)
        second = await self.connector.order_book_tracker.data_source.get_new_order_book(self.PAIR)
        self.assertIsNot(second, first)
        self.assertEqual(201, second.get_price(True))
        self.assertEqual(201, first.get_price(True))
        self.assertEqual(asked + 1, len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH)))  # the poll still waits
        # This one goes too when it is too old.
        await self.until(lambda: self.connector._last_good_quote(self.PAIR).is_old)
        self.assertTrue(self.ask_price().is_nan())
        self.assert_is_empty(first)

    async def test_another_book_that_the_tracker_has_for_a_pair_gets_its_price_without_a_poll(self):
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 60)
        self.patch(CONSTANTS, "QUOTE_REQUEST_TIMEOUT", 5.0)  # no later poll repairs a first one that was too slow
        self.patch(PolledOrderBookDataSource, "AGE_CHECK_INTERVAL", 0.05)
        await self.start_until_ready()
        await self.until(lambda: self.ask_price() == 101)
        before, book = self.connector.get_order_book(self.PAIR), PolledOrderBook()
        self.connector.order_books[self.PAIR] = book
        self.assert_is_empty(book)
        await self.until(lambda: not book.snapshot[1].empty)
        self.assertEqual(101, book.get_price(True))
        self.assert_is_empty(before)

    async def test_a_book_that_was_emptied_by_a_stop_gets_its_price_back_without_a_poll(self):
        self.patch(CONSTANTS, "QUOTE_REQUEST_TIMEOUT", 5.0)
        self.patch(PolledOrderBookDataSource, "AGE_CHECK_INTERVAL", 0.05)
        await self.start_until_ready()
        await self.until(lambda: self.ask_price(self.OTHER_PAIR) == 6)
        before = self.connector.get_order_book(self.OTHER_PAIR)  # somebody goes on holding it
        await self.connector.stop_network()
        self.assertTrue(self.ask_price(self.OTHER_PAIR).is_nan())
        # After the start only the first pair has a new book. The other one waits with the one from before the stop.
        may_go_on = self.hold_the_start()
        self.stand_in.drop_next_request(PlainDialect.QUOTES_PATH)
        await self.connector.start_network()
        await self.until(lambda: self.ask_price(self.OTHER_PAIR) == 6, seconds=4)  # the poll waits for longer
        self.assertFalse(self.connector.order_book_tracker.ready)
        self.assertEqual(6, before.get_price(True))
        # Then it has a new one too. Nothing looks at the age of the price in the old one any more, so that goes.
        may_go_on.set()
        await self.until(lambda: self.connector.order_book_tracker.ready)
        self.assertEqual(6, self.ask_price(self.OTHER_PAIR))
        self.assertIsNot(before, self.connector.get_order_book(self.OTHER_PAIR))
        self.assert_is_empty(before)

    async def assert_a_pair_without_a_rule_has_no_price(self):
        await self.until(lambda: self.connector.ready and self.last_trade_price() == Decimal("5.25"))
        self.stand_in.dialect.pairs = [self.PAIR]
        await self.connector._update_trading_rules()
        # The exchange still gives prices for it, and the last one is young.
        self.assertFalse(self.connector._last_good_quote(self.OTHER_PAIR).is_old)
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.connector._get_last_traded_price(self.OTHER_PAIR)
        self.assertEqual(100.5, await self.connector._get_last_traded_price(self.PAIR))
        await self.connector._update_quotes([self.PAIR, self.OTHER_PAIR])
        for _ in range(5):
            self.assertTrue(self.connector.ready)
            self.assertTrue(self.ask_price(self.OTHER_PAIR).is_nan())
            self.assertTrue(self.connector.get_mid_price(self.OTHER_PAIR).is_nan())
            self.assertTrue(self.last_trade_price().is_nan())
            self.assertEqual(101, self.ask_price())
            await asyncio.sleep(0.05)
        self.stand_in.dialect.pairs = []
        await self.connector._update_trading_rules()
        self.assertFalse(self.connector.ready)
        self.assertTrue(self.ask_price().is_nan())
        self.stand_in.dialect.pairs = [self.PAIR, self.OTHER_PAIR]
        await self.connector._update_trading_rules()
        await self.until(lambda: self.ask_price() == 101 and self.ask_price(self.OTHER_PAIR) == 6)
        await self.until(lambda: self.connector.ready)

    async def test_a_pair_that_loses_its_trading_rule_has_no_price_from_then_on(self):
        await self.start_until_ready()
        await self.assert_a_pair_without_a_rule_has_no_price()

    async def test_a_pair_that_loses_its_trading_rule_has_no_price_without_trading_either(self):
        self.connector = self.new_connector([self.PAIR, self.OTHER_PAIR], trading_required=False)
        await self.connector.start_network()
        await self.assert_a_pair_without_a_rule_has_no_price()

    async def test_a_quote_of_a_pair_without_a_trading_rule_is_never_shown(self):
        """The list of the names can have a pair whose trading rule is left out."""
        await self.start_until_ready()
        await self.until(lambda: self.ask_price(self.OTHER_PAIR) == 6)
        rules = self.connector._format_trading_rules

        async def rules_of_one_pair(answer):
            return [rule for rule in await rules(answer) if rule.trading_pair == self.PAIR]

        self.patch(self.connector, "_format_trading_rules", rules_of_one_pair)
        await self.connector._update_trading_rules()
        asked = len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH))
        await self.until(lambda: len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH)) > asked + 2)
        self.assertIn(self.OTHER_PAIR, self.stand_in.requests_for(PlainDialect.QUOTES_PATH)[-1].parameters["pairs"])
        self.assertTrue(self.ask_price(self.OTHER_PAIR).is_nan())
        self.assertEqual(101, self.ask_price())

    async def assert_it_brings_no_price_back(self, snapshot):
        """The router of the tracker had already passed this snapshot on when the price went."""
        waiting = self.connector.order_book_tracker._tracking_message_queues[self.OTHER_PAIR]
        self.assertEqual(6, snapshot.asks[0].price)
        self.assertTrue(self.ask_price(self.OTHER_PAIR).is_nan())
        waiting.put_nowait(snapshot)
        for _ in range(20):
            await asyncio.sleep(0)
            self.assertTrue(self.ask_price(self.OTHER_PAIR).is_nan())
            self.assertTrue(self.connector.get_mid_price(self.OTHER_PAIR).is_nan())
        # The tracker has read it. Meanwhile a poll can have put another one there.
        self.assertFalse(any(message is snapshot for message in waiting._queue))

    async def test_a_snapshot_on_its_way_brings_no_price_back_after_the_trading_rule_has_gone(self):
        await self.start_until_ready()
        await self.until(lambda: self.ask_price(self.OTHER_PAIR) == 6)
        snapshot = self.connector.order_book_tracker.data_source._snapshot_message(self.OTHER_PAIR)
        self.stand_in.dialect.pairs = [self.PAIR]
        await self.connector._update_trading_rules()
        await self.assert_it_brings_no_price_back(snapshot)
        self.assertEqual(101, self.ask_price())

    async def test_a_snapshot_on_its_way_brings_no_price_back_that_is_too_old(self):
        self.patch(CONSTANTS, "PRICE_MAX_AGE", 0.6)
        await self.start_until_ready()
        await self.until(lambda: self.ask_price(self.OTHER_PAIR) == 6)
        snapshot = self.connector.order_book_tracker.data_source._snapshot_message(self.OTHER_PAIR)
        del self.stand_in.quotes[self.OTHER_PAIR]
        await self.until(lambda: self.ask_price(self.OTHER_PAIR).is_nan())
        await self.assert_it_brings_no_price_back(snapshot)

    async def test_a_snapshot_on_its_way_brings_no_price_back_that_is_too_old_in_paper_trading(self):
        """The books of paper trading are of another class, which writes down what the tracker gives it."""
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 60)
        tracker, pair = self.connector.order_book_tracker, self.OTHER_PAIR
        paper = PaperTradeExchange(tracker, PlainPolledExchange, "plain_polled")
        await paper.start_network()
        await self.until(lambda: paper.ready and paper.get_price(pair, True) == 6)
        snapshot = tracker.data_source._snapshot_message(pair)
        self.assertEqual(6, snapshot.asks[0].price)
        self.patch(CONSTANTS, "PRICE_MAX_AGE", -1.0)  # from now on each quote is too old
        self.assertTrue(paper.get_price(pair, True).is_nan())
        waiting = tracker._tracking_message_queues[pair]
        # The empty snapshot is through. So nothing comes after this one that would take its price away again.
        await self.until(lambda: tracker._order_book_snapshot_stream.empty() and waiting.empty())
        waiting.put_nowait(snapshot)
        for _ in range(20):
            await asyncio.sleep(0)
            self.assertTrue(paper.get_price(pair, True).is_nan())
        self.assertTrue(waiting.empty())

    async def test_a_book_has_no_price_before_the_first_trading_rules(self):
        """The names of the pairs are there already, so the prices can be asked for. The market data provider starts such a
        connector without trading, and reads a price as soon as the book has one."""
        for trading_required in (False, True):
            with self.subTest(trading_required=trading_required):
                self.connector = self.new_connector([self.PAIR], trading_required=trading_required)
                await self.connector.trading_pair_symbol_map()
                self.stand_in.drop_next_request(PlainDialect.PAIRS_PATH)
                await self.connector.start_network()
                tracker = self.connector.order_book_tracker
                await self.until(lambda: tracker.ready and self.connector._last_good_quote(self.PAIR) is not None)
                for _ in range(5):
                    self.assertEqual({}, self.connector.trading_rules)
                    self.assertEqual([True, True], [side.empty for side in tracker.order_books[self.PAIR].snapshot])
                    self.assertTrue(self.ask_price().is_nan())
                    self.assertTrue(self.connector.get_price_by_type(self.PAIR, PriceType.MidPrice).is_nan())
                    await asyncio.sleep(0.05)
                # The next request for the rules is answered, and the price is there at once.
                await self.connector._update_trading_rules()
                self.assertEqual(101, self.ask_price())
                await self.connector.stop_network()

    async def test_paper_trading_has_prices_without_the_trading_rules(self):
        """It starts the order book tracker and nothing else of the connector."""
        paper = PaperTradeExchange(self.connector.order_book_tracker, PlainPolledExchange, "plain_polled")
        await paper.start_network()
        await self.until(lambda: paper.ready and paper.get_price(self.PAIR, True) == 101)
        self.assertEqual({}, self.connector.trading_rules)
        self.stand_in.set_quote(self.PAIR, 110, 111)
        await self.until(lambda: paper.get_price(self.PAIR, True) == 111)
        # It also stops nothing but the tracker. The prices are young, but nobody looks at their age from now on.
        books = list(self.connector.order_books.values())
        await paper.stop_network()
        await self.until(lambda: all(side.empty for book in books for side in book.snapshot), seconds=5)
        self.assertTrue(all(math.isnan(book.last_trade_price) for book in books))
        self.assertFalse(self.connector._last_good_quote(self.PAIR).is_old)
        # A start begins with a stop. The end of the listener from before does not disturb the next one.
        for ask in (121, 131):
            await paper.start_network()
            self.stand_in.set_quote(self.PAIR, 120, ask)
            await self.until(lambda: paper.ready and paper.get_price(self.PAIR, True) == ask)

    async def test_the_book_is_empty_while_the_exchange_is_silent_and_fills_again(self):
        self.patch(CONSTANTS, "PRICE_MAX_AGE", 0.6)
        await self.start_until_ready()
        await self.until(lambda: self.ask_price() == 101 and self.last_trade_price() == Decimal("5.25"))
        self.stand_in.stop()
        await self.until(lambda: self.ask_price().is_nan() and self.ask_price(self.OTHER_PAIR).is_nan())
        self.assertTrue(self.connector.get_mid_price(self.PAIR).is_nan())
        self.assertTrue(self.last_trade_price().is_nan())
        # Without a price it stays ready: a strategy sees that there is none.
        self.assertTrue(self.connector.ready)
        self.stand_in.set_quote(self.PAIR, 110, 111)
        self.stand_in.start()
        await self.until(lambda: self.ask_price() == 111)

    async def test_a_pair_without_a_price_does_not_keep_the_others_from_starting(self):
        del self.stand_in.quotes[self.PAIR]
        await self.start_until_ready()
        self.assertTrue(self.ask_price().is_nan())
        await self.until(lambda: self.ask_price(self.OTHER_PAIR) == 6)
        self.stand_in.set_quote(self.PAIR, 100, 101)
        await self.until(lambda: self.ask_price() == 101)

    async def test_a_pair_can_be_added_and_removed_while_it_runs(self):
        self.connector = self.new_connector([self.PAIR])
        await self.start_until_ready()
        self.assertTrue(await self.connector.add_trading_pair(self.OTHER_PAIR))
        await self.until(lambda: self.ask_price(self.OTHER_PAIR) == 6)
        self.assertTrue(await self.connector.remove_trading_pair(self.OTHER_PAIR))
        asked = len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH))
        await self.until(lambda: len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH)) > asked + 2)
        self.assertEqual({"pairs": self.PAIR}, self.stand_in.requests_for(PlainDialect.QUOTES_PATH)[-1].parameters)

    async def test_a_removed_pair_shows_no_price(self):
        self.patch(CONSTANTS, "QUOTE_REQUEST_TIMEOUT", 5.0)
        await self.start_until_ready()
        await self.until(lambda: self.ask_price(self.OTHER_PAIR) == 6 and self.last_trade_price() == Decimal("5.25"))
        book = self.connector.get_order_book(self.OTHER_PAIR)  # somebody goes on holding it
        source = self.connector.order_book_tracker.data_source
        may_go_on = await self.hold_a_poll()  # with a price for both pairs
        self.assertTrue(await self.connector.remove_trading_pair(self.OTHER_PAIR))
        for is_answered in (False, True):
            with self.subTest(is_answered=is_answered):
                self.assertNotIn(self.OTHER_PAIR, self.connector.order_books)
                self.assert_is_empty(book)
                # The exchange still has a price for it. A request for this pair alone does not bring it back either.
                with self.assertRaises(PolledAnswerIncompleteError):
                    await self.connector._get_last_traded_price(self.OTHER_PAIR)
                self.assert_is_empty(await source.get_new_order_book(self.OTHER_PAIR))
                self.assertIsNone(self.connector._last_good_quote(self.OTHER_PAIR))
                self.assertTrue(math.isnan((await source.get_last_traded_prices([self.OTHER_PAIR]))[self.OTHER_PAIR]))
            asked = len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH))
            may_go_on.set()
            await self.until(lambda: len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH)) > asked + 1)
        self.assertEqual(101, self.ask_price())

    async def test_a_pair_that_comes_back_does_not_get_its_price_from_before(self):
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 60)
        self.patch(CONSTANTS, "QUOTE_REQUEST_TIMEOUT", 5.0)
        await self.start_until_ready()
        await self.until(lambda: self.ask_price(self.OTHER_PAIR) == 6)
        self.assertTrue(await self.connector.remove_trading_pair(self.OTHER_PAIR))
        self.stand_in.set_quote(self.OTHER_PAIR, 7, 8, last="7.5")
        self.assertTrue(await self.connector.add_trading_pair(self.OTHER_PAIR))
        self.assertEqual([7.5] * 4 + [7, 8] * 2, await self.prices_everywhere())

    async def test_an_answer_from_before_the_removal_brings_no_price_after_the_pair_has_come_back(self):
        self.patch(CONSTANTS, "QUOTE_REQUEST_TIMEOUT", 5.0)
        await self.start_until_ready()
        await self.until(lambda: self.ask_price(self.OTHER_PAIR) == 6)
        may_go_on = await self.hold_a_poll()  # with a price for both pairs
        self.assertTrue(await self.connector.remove_trading_pair(self.OTHER_PAIR))
        del self.stand_in.quotes[self.OTHER_PAIR]
        self.assertTrue(await self.connector.add_trading_pair(self.OTHER_PAIR))
        for _ in range(2):
            self.assertTrue(self.ask_price(self.OTHER_PAIR).is_nan())
            self.assertIsNone(self.connector._last_good_quote(self.OTHER_PAIR))
            asked = len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH))
            may_go_on.set()
            await self.until(lambda: len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH)) > asked + 1)
        self.stand_in.set_quote(self.OTHER_PAIR, 7, 8)
        await self.until(lambda: self.ask_price(self.OTHER_PAIR) == 8)

    async def test_a_pair_that_is_removed_during_the_start_takes_no_other_book_away(self):
        may_go_on = self.hold_the_start()
        await self.connector.start_network()
        await self.until(lambda: self.PAIR in self.connector.order_books)
        removing = asyncio.ensure_future(self.connector.remove_trading_pair(self.PAIR))
        await asyncio.sleep(0.2)
        may_go_on.set()
        self.assertTrue(await removing)
        await self.until(lambda: self.connector.order_book_tracker.ready and self.connector.trading_rules)
        self.assertEqual([self.OTHER_PAIR], list(self.connector.order_books))
        self.assertEqual([self.OTHER_PAIR], self.connector.trading_pairs)
        await self.until(lambda: self.ask_price(self.OTHER_PAIR) == 6)

    async def test_a_start_during_the_removal_of_a_pair_takes_no_other_book_away(self):
        for steps in range(5):  # of the removal, before the network starts once more
            with self.subTest(steps=steps):
                self.connector = self.new_connector([self.PAIR, self.OTHER_PAIR])
                tracker, before = self.connector.order_book_tracker, asyncio.all_tasks()
                await self.start_until_ready()
                await self.until(lambda: self.ask_price() == 101 and self.ask_price(self.OTHER_PAIR) == 6)
                book = self.connector.get_order_book(self.OTHER_PAIR)
                may_go_on = self.hold_the_start()
                removing = asyncio.ensure_future(self.connector.remove_trading_pair(self.PAIR))
                for _ in range(steps):
                    await asyncio.sleep(0)
                await self.connector.start_network()
                await asyncio.sleep(0.05)
                may_go_on.set()
                self.assertTrue(await removing)
                await self.until(lambda: tracker.ready)
                self.assertEqual([self.OTHER_PAIR], self.connector.trading_pairs)
                self.assertEqual([self.OTHER_PAIR], list(self.connector.order_books))
                # The start has made a new book for the other pair, and a task that looks after it.
                self.assertIsNot(book, self.connector.get_order_book(self.OTHER_PAIR))
                self.assertEqual([self.OTHER_PAIR], list(tracker._tracking_tasks))
                await self.until(lambda: self.ask_price(self.OTHER_PAIR) == 6)
                await self.connector.stop_network()
                await self.until(lambda: not asyncio.all_tasks() - before, seconds=5)

    async def test_other_prices_with_the_same_time_of_the_exchange_get_everywhere(self):
        """The time of an exchange can be a coarse one, so that two different answers have the same."""
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 60)
        self.patch(CONSTANTS, "QUOTE_REQUEST_TIMEOUT", 5.0)
        await self.start_until_ready()
        await self.until(lambda: self.ask_price(self.OTHER_PAIR) == 6)
        self.assertEqual([5.25] * 4 + [5, 6] * 2, await self.prices_everywhere())
        exchange_time = self.connector._last_good_quote(self.OTHER_PAIR).book.exchange_time
        self.stand_in.change_next_answer(PlainDialect.QUOTES_PATH, quotes=[
            {"pair": self.OTHER_PAIR, "bid": "7", "ask": "8", "last": "7.5", "time": exchange_time}])
        await self.connector._update_quotes([self.OTHER_PAIR])
        self.assertEqual(exchange_time, self.connector._last_good_quote(self.OTHER_PAIR).book.exchange_time)
        self.assertEqual([7.5] * 4 + [7, 8] * 2, await self.prices_everywhere())

    async def test_every_place_takes_the_price_from_the_same_quote(self):
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 60)
        self.patch(CONSTANTS, "QUOTE_REQUEST_TIMEOUT", 5.0)
        await self.start_until_ready()
        await self.until(lambda: self.ask_price(self.OTHER_PAIR) == 6)
        source, pair = self.connector.order_book_tracker.data_source, self.OTHER_PAIR
        # The exchange has other prices by now, but nobody asks as long as the quote is good.
        self.stand_in.set_quote(pair, 7, 8, last="7.5")
        asked = len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH))
        self.assertEqual([5.25] * 4 + [5, 6] * 2, await self.prices_everywhere())
        self.assertEqual(asked, len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH)))
        # It gets too old, and the only answer has older prices. The book is empty long before the next poll.
        self.patch(CONSTANTS, "PRICE_MAX_AGE", 1.0)
        self.stand_in.set_quote(pair, 7, 8, last="7.5", age_seconds=60)
        await self.until(lambda: self.ask_price(pair).is_nan(), seconds=5)
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.connector._get_last_traded_price(pair)
        self.assertEqual([], list((await source.get_new_order_book(pair)).ask_entries()))
        self.assertTrue(math.isnan((await source.get_last_traded_prices([pair]))[pair]))
        self.assertTrue(self.ask_price(pair).is_nan() and self.last_trade_price().is_nan())
        # One newer answer, and each place has it.
        self.stand_in.set_quote(pair, 7, 8, last="7.5")
        asked = len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH))
        self.assertEqual([7.5] * 4 + [7, 8] * 2, await self.prices_everywhere())
        self.assertEqual(asked + 1, len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH)))
