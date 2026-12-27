"""The prices of a connector that only asks: how they get into the order books, and that an old one never stays there."""

import asyncio
import math
import time
import unittest
from decimal import Decimal
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import (
    PlainExchangeTestCase,
    PlainPolledExchange,
)
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect
from unittest.mock import AsyncMock

from hummingbot.connector.exchange.paper_trade.paper_trade_exchange import PaperTradeExchange
from hummingbot.connector.utilities.polled_exchange import polled_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_order_book_data_source import (
    ExchangeClock,
    PolledBook,
    PolledOrderBook,
    PolledOrderBookDataSource,
    PolledQuote,
)
from hummingbot.core.data_type.common import PriceType
from hummingbot.core.data_type.order_book_message import OrderBookMessageType
from hummingbot.core.data_type.order_book_tracker import OrderBookTracker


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


class TestTheAgeOfAQuote(unittest.TestCase):
    """All times are in seconds from the same start. The moments are the real time that passes."""

    START = 1_700_000_000.0

    def setUp(self):
        self.known_after = []  # each quote with what was known of the clock of the exchange after its answer

    def known_with(self, quote):
        return next((known for other, known in reversed(self.known_after) if other is quote), None)

    def next_answer(self, last_quote, known, moment, clock, exchange_time, took=0.0):
        """What the connector does with an answer: the quote, and what is known of the clock of the exchange from then on."""
        book = a_book(exchange_time=None if exchange_time is None else self.START + exchange_time)
        now_known = ExchangeClock.after_answer(
            known, book.exchange_time, asked_at=moment, took=took, clock=self.START + clock)
        if now_known is None:
            return None, known
        quote = PolledQuote.of_answer(book, last_quote, now_known, asked_at=moment, clock=self.START + clock)
        return quote, now_known

    def answer(self, last_quote, moment, clock, exchange_time, took=0.0):
        """The quote of the answer that comes right after the one of last_quote."""
        quote, known = self.next_answer(
            last_quote, self.known_with(last_quote), moment, clock, exchange_time, took)
        if quote is not None:
            self.known_after.append((quote, known))
        return quote

    def ages(self, last_quote, answers):
        """
        The age of the prices of each answer, or None if they are not used. Like the connector this keeps what is known of
        the clock of the exchange also then. An answer is its moment, and how far the clock of this computer and the time
        that the exchange gives are ahead of it.
        """
        known, ages = self.known_with(last_quote), []
        for moment, clock, exchange_time in answers:
            quote, known = self.next_answer(last_quote, known, moment, moment + clock, moment + exchange_time)
            if quote is not None and quote.age_when_asked <= CONSTANTS.PRICE_MAX_AGE:
                last_quote = quote
                ages.append(quote.age_when_asked)
            else:
                ages.append(None)
        return ages

    def test_a_clock_that_is_set_back_makes_no_prices_young(self):
        first = self.answer(None, 0, clock=0, exchange_time=0)
        self.assertEqual(0, first.age_when_asked)
        # 20 seconds later the clock is back by a minute, and a server of the exchange answers that lags behind.
        self.assertIsNone(self.answer(first, 20, clock=-40, exchange_time=-1))
        self.assertEqual(20, self.answer(first, 20, clock=-40, exchange_time=0).age_when_asked)
        self.assertAlmostEqual(19, self.answer(first, 20, clock=-40, exchange_time=1).age_when_asked, delta=0.01)
        # The prices of right now are still taken.
        self.assertAlmostEqual(0, self.answer(first, 20, clock=-40, exchange_time=20).age_when_asked, delta=0.01)
        # The first prices had an age already, and only the clock from before told it.
        lagging = self.answer(None, 0, clock=13, exchange_time=0)
        self.assertEqual(13, lagging.age_when_asked)
        self.assertAlmostEqual(17, self.answer(lagging, 5, clock=-42, exchange_time=1).age_when_asked, delta=0.01)

    def test_after_a_long_silence_prices_are_as_old_as_they_are(self):
        first = self.answer(None, 0, clock=0, exchange_time=0)
        for silence in (60, 3600, 86400):
            # The clock is right, or back by a minute, or back to where it was, or back by just as much as the prices lag.
            for clock in (silence, silence - 60, 0, silence - 30):
                with self.subTest(silence=silence, clock=clock):
                    lagging = self.answer(first, silence, clock=clock, exchange_time=silence - 30)
                    self.assertAlmostEqual(30, lagging.age_when_asked, delta=0.2)
                    current = self.answer(first, silence, clock=clock, exchange_time=silence)
                    self.assertAlmostEqual(0, current.age_when_asked, delta=0.2)

    def test_prices_that_lag_do_not_get_younger_with_the_number_of_answers(self):
        quote = self.answer(None, 0, clock=0, exchange_time=0)
        for moment in range(15, 5000, 5):
            # The clock is back by a minute, so it does not show what the exchange shows.
            quote = self.answer(quote, moment, clock=moment - 60, exchange_time=moment - 10)
            self.assertAlmostEqual(10, quote.age_when_asked, delta=0.01)

    def test_a_clock_that_is_a_little_behind_is_put_right_by_the_exchange(self):
        first = self.answer(None, 0, clock=-5, exchange_time=0)
        self.assertEqual(0, first.age_when_asked)
        self.assertAlmostEqual(4, self.answer(first, 5, clock=0, exchange_time=1).age_when_asked, delta=0.1)

    def test_a_time_that_is_far_ahead_or_no_number_does_not_count(self):
        good = self.answer(None, 0, clock=0, exchange_time=0)
        for exchange_time in (3600, 10, math.inf, math.nan):
            for last_quote in (None, good):
                with self.subTest(exchange_time=exchange_time, last_quote=last_quote):
                    self.assertIsNone(self.answer(last_quote, 1, clock=1, exchange_time=exchange_time))

    def test_what_made_later_prices_look_older_is_forgotten(self):
        for what, last_quote in (
            ("a time that was a little ahead", self.answer(None, 0, clock=0, exchange_time=7)),
            ("a clock that was ahead and is put right", self.answer(None, 0, clock=14, exchange_time=0)),
        ):
            with self.subTest(what):
                ages = []
                for moment in range(10, 2000, 5):
                    last_quote = self.answer(last_quote, moment, clock=moment, exchange_time=moment)
                    ages.append(last_quote.age_when_asked)
                self.assertGreater(ages[0], 5)
                self.assertLess(max(ages), CONSTANTS.PRICE_MAX_AGE)
                self.assertAlmostEqual(0, ages[-1], delta=0.01)

    def test_a_slow_answer_does_not_make_later_prices_look_older(self):
        slow = self.answer(None, 0, clock=0, exchange_time=4, took=4.5)
        self.assertEqual(0, slow.age_when_asked)
        self.assertAlmostEqual(0, self.answer(slow, 5, clock=5, exchange_time=5).age_when_asked, delta=0.01)

    def test_without_a_time_of_the_exchange_only_the_order_of_the_requests_counts(self):
        first = self.answer(None, 5, clock=5, exchange_time=None)
        self.assertEqual(0, first.age_when_asked)
        self.assertIsNone(self.answer(first, 4, clock=4, exchange_time=None))
        self.assertEqual(0, self.answer(first, 6, clock=-60, exchange_time=None).age_when_asked)

    def test_an_answer_without_a_time_lets_no_older_prices_in(self):
        first = self.answer(None, 0, clock=0, exchange_time=0)
        for clock in (5, -55):
            without_time = self.answer(first, 5, clock=clock, exchange_time=None)
            self.assertEqual(0, without_time.age_when_asked)
            again = self.answer(without_time, 6, clock=clock + 1, exchange_time=None)
            for last_quote, asked_at in ((without_time, 5), (again, 6)):
                with self.subTest(clock=clock, asked_at=asked_at):
                    # From before the last time that the exchange gave, the same time, and from before the last answer.
                    for exchange_time in (-4, 0, 1, asked_at - 0.1):
                        self.assertIsNone(self.answer(last_quote, 10, clock=clock + 5, exchange_time=exchange_time))
                    later = self.answer(last_quote, 10, clock=clock + 5, exchange_time=8)
                    self.assertAlmostEqual(2, later.age_when_asked, delta=0.01)

    def test_a_clock_that_is_far_ahead_for_a_moment_keeps_no_later_prices_away(self):
        first = self.answer(None, 0, clock=0, exchange_time=0)
        # The clock is an hour ahead just when an answer without a time comes. Then it is right again.
        without_time = self.answer(first, 5, clock=3605, exchange_time=None)
        self.assertEqual(0, without_time.age_when_asked)
        self.assertIsNone(self.answer(without_time, 10, clock=10, exchange_time=4))
        later = self.answer(without_time, 10, clock=10, exchange_time=10)
        self.assertIsNotNone(later)
        self.assertAlmostEqual(0, later.age_when_asked, delta=0.01)

    def test_a_clock_that_is_back_by_as_much_as_the_prices_lag_never_makes_them_younger(self):
        """The clock and the exchange show the same time then. But they have already agreed on a later one."""
        first = self.answer(None, 0, clock=0, exchange_time=0)
        for silence in (15, 3600):
            for lag in (5, 10, 14.9, 15.1, 60):
                with self.subTest(silence=silence, lag=lag):
                    ages = self.ages(first, [(moment, -lag, -lag) for moment in range(silence, silence + 10000, 5)])
                    if lag > CONSTANTS.PRICE_MAX_AGE:
                        self.assertEqual({None}, set(ages))
                    else:
                        self.assertNotIn(None, ages)
                        self.assertAlmostEqual(lag, min(ages), delta=0.001)
                        self.assertAlmostEqual(lag, max(ages), delta=0.001)

    def test_a_clock_that_goes_back_step_by_step_with_the_prices_never_makes_them_younger(self):
        """Each step is so small that the clock and the exchange still seem to agree with what they said before."""
        first = self.answer(None, 0, clock=0, exchange_time=0)
        for step in (0.1, 0.5, 0.9):
            with self.subTest(step=step):
                behind = [(moment, min(14, step * moment / 5)) for moment in range(5, 5000, 5)]
                ages = self.ages(first, [(moment, -lag, -lag) for moment, lag in behind])
                self.assertNotIn(None, ages)
                self.assertLess(max(abs(age - lag) for age, (_, lag) in zip(ages, behind)), 0.1)

    def test_a_clock_that_was_ahead_at_the_first_answer_does_not_keep_prices_away_for_ever(self):
        """That answer had no time. So only the clock said how late it was, and then the clock is put right."""
        answers = int(ExchangeClock.TAKEN_BACK_AFTER / 5)
        for ahead in (20, 60, 3600):
            with self.subTest(ahead=ahead):
                first = self.answer(None, 0, clock=ahead, exchange_time=None)
                ages = self.ages(first, [(moment, 0, 0) for moment in range(5, 1000, 5)])
                # At first nobody knows which of the two clocks was right.
                self.assertEqual([None] * (answers - 1), ages[:answers - 1])
                self.assertEqual({0}, set(ages[answers - 1:]))

    def test_the_first_clock_counts_as_long_as_the_exchange_does_not_agree_with_the_later_one(self):
        first = self.answer(None, 0, clock=0, exchange_time=None)
        # The first clock was right. Now it is back by a minute, and the prices lag by half a minute.
        self.assertEqual({None}, set(self.ages(first, [(moment, -60, -30) for moment in range(35, 2000, 5)])))
        # The prices of right now are taken, also with this clock.
        self.assertEqual({0}, set(self.ages(first, [(moment, -60, 0) for moment in range(35, 2000, 5)])))

    def test_only_what_is_heard_counts_as_the_same_time(self):
        first = self.answer(None, 0, clock=60, exchange_time=None)
        # A silence of an hour between two answers counts like PRICE_MAX_AGE.
        answers = int(ExchangeClock.TAKEN_BACK_AFTER / CONSTANTS.PRICE_MAX_AGE)
        ages = self.ages(first, [(moment, 0, 0) for moment in range(3600, 3600 * 40, 3600)])
        self.assertEqual([None] * (answers - 1), ages[:answers - 1])
        self.assertEqual({0}, set(ages[answers - 1:]))
        # If the clock turns out to be behind in between, it begins again.
        ages = self.ages(first, [(moment, -5 if moment == 290 else 0, 0) for moment in range(5, 1000, 5)])
        self.assertEqual(290 + ExchangeClock.TAKEN_BACK_AFTER, 5 * (ages.index(0) + 1))
        # Prices that lag now and then do not make it begin again.
        ages = self.ages(first, [(moment, 0, -3 if moment % 10 else 0) for moment in range(5, 1000, 5)])
        self.assertEqual(2 * ExchangeClock.TAKEN_BACK_AFTER, 5 * (ages.index(0) + 1))
        self.assertEqual({0, 3}, set(ages[ages.index(0):]))

    def test_a_clock_that_is_far_ahead_for_one_answer_is_not_kept(self):
        self.assertEqual(
            [None, 0, None, 0], self.ages(None, [(0, 3600, 0), (5, 0, 0), (10, 3600, 0), (15, 0, 0)]))

    def test_a_monotonic_clock_that_runs_too_fast_makes_no_prices_old(self):
        first = self.answer(None, 0, clock=0, exchange_time=0)
        # By 0.1 %, which is far more than any real one. In the end it is ahead by 50 seconds.
        ages = self.ages(first, [(moment, -moment / 1000, -moment / 1000) for moment in range(5, 50000, 5)])
        self.assertNotIn(None, ages)
        self.assertLess(max(ages), 1)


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
        self.assertEqual({self.PAIR: None, self.OTHER_PAIR: None}, self.source._shown_quotes)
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

    async def test_a_quote_that_the_exchange_calls_old_is_never_shown(self):
        self.stand_in.set_quote(self.PAIR, 100, 101, age_seconds=60)
        self.listen()
        for _ in range(3):
            message = await self.next_message()
            self.assertEqual(([], [], 0), (message.bids, message.asks, message.update_id))
        self.stand_in.set_quote(self.PAIR, 100, 101, age_seconds=5)
        await self.message_that(lambda message: message.bids)

    async def test_the_answer_to_an_earlier_request_does_not_replace_a_later_one(self):
        may_answer = asyncio.Event()
        books = [a_book(bid="1", ask="2"), a_book(bid="3", ask="4")]

        async def request_quotes(trading_pairs):
            book = books.pop(0)
            if books:
                await may_answer.wait()
            return {self.PAIR: book}

        self.patch(self.connector, "_request_quotes", request_quotes)
        slow = asyncio.ensure_future(self.connector._update_quotes([self.PAIR]))
        await asyncio.sleep(0.05)
        await self.connector._update_quotes([self.PAIR])
        may_answer.set()
        await slow
        self.assertEqual(Decimal("3.5"), self.connector._last_good_quote(self.PAIR).book.price)

    async def quote_after(self, book):
        """The last good quote after an answer with this book."""
        self.patch(self.connector, "_request_quotes", AsyncMock(return_value={self.PAIR: book}))
        await self.connector._update_quotes([self.PAIR])
        return self.connector._last_good_quote(self.PAIR)

    async def test_prices_that_the_exchange_calls_older_do_not_replace_newer_ones(self):
        now = time.time()
        newer = a_book(bid="3", ask="4", exchange_time=now)
        self.assertIs(newer, (await self.quote_after(newer)).book)
        # A server of the exchange that lags behind. On its own this would still be young enough.
        older = a_book(bid="1", ask="2", exchange_time=now - 10)
        self.assertIs(newer, (await self.quote_after(older)).book)
        newest = a_book(bid="5", ask="6", exchange_time=now + 0.5)
        self.assertIs(newest, (await self.quote_after(newest)).book)

    async def test_prices_without_a_time_are_not_replaced_by_older_ones(self):
        now = time.time()
        await self.quote_after(a_book(exchange_time=now))
        without_time = a_book(bid="3", ask="4")
        self.assertIs(without_time, (await self.quote_after(without_time)).book)
        older = a_book(bid="1", ask="2", exchange_time=now - 4)
        self.assertIs(without_time, (await self.quote_after(older)).book)
        newer = a_book(bid="5", ask="6", exchange_time=time.time() + 0.5)
        self.assertIs(newer, (await self.quote_after(newer)).book)

    async def test_one_wrong_time_of_the_exchange_does_not_keep_later_prices_away(self):
        # How old these prices are cannot be known, so they are not shown either.
        self.assertIsNone(await self.quote_after(a_book(exchange_time=time.time() + 3600)))
        right = a_book(bid="3", ask="4", exchange_time=time.time())
        self.assertIs(right, (await self.quote_after(right)).book)
        self.assertIs(right, (await self.quote_after(a_book(exchange_time=time.time() + 3600))).book)
        later = a_book(bid="5", ask="6", exchange_time=time.time() + 0.1)
        self.assertIs(later, (await self.quote_after(later)).book)

    async def test_a_clock_that_is_set_back_does_not_make_the_same_prices_younger(self):
        self.patch(CONSTANTS, "PRICE_MAX_AGE", 1.0)
        now = time.time()
        first = await self.quote_after(a_book(exchange_time=now))
        self.assertFalse(first.is_old)
        self.patch(self.connector, "_time", return_value=now - 60)
        for _ in range(6):
            await asyncio.sleep(0.2)
            quote = await self.quote_after(a_book(exchange_time=now))
            self.assertAlmostEqual(first.age, quote.age, delta=0.1)
        self.assertTrue(quote.is_old)
        # Prices with the time of right now are new.
        self.assertFalse((await self.quote_after(a_book(exchange_time=now + first.age))).is_old)

    async def test_a_clock_that_is_set_back_does_not_bring_other_old_prices_back(self):
        self.patch(CONSTANTS, "PRICE_MAX_AGE", 0.5)
        now = time.time()
        first = await self.quote_after(a_book(exchange_time=now))
        await asyncio.sleep(0.8)
        self.assertTrue(first.is_old)
        self.patch(self.connector, "_time", return_value=now - 60)
        # A server that lags behind: earlier prices than the ones that are too old, the same, and hardly later ones.
        for exchange_time in (now - 0.1, now, now + 0.1):
            self.assertIs(first, await self.quote_after(a_book(bid="1", ask="2", exchange_time=exchange_time)))
        right = a_book(bid="3", ask="4", exchange_time=now + first.age)
        quote = await self.quote_after(right)
        self.assertIs(right, quote.book)
        self.assertFalse(quote.is_old)

    async def test_a_clock_that_was_ahead_at_the_start_keeps_prices_away_only_for_a_while(self):
        self.patch(ExchangeClock, "TAKEN_BACK_AFTER", 0.5)
        clock = self.patch(self.connector, "_time", side_effect=lambda: time.time() + 60)
        without_time = a_book(bid="1", ask="2")
        self.assertIs(without_time, (await self.quote_after(without_time)).book)
        clock.side_effect = time.time  # it is put right

        async def is_used():
            book = a_book(bid="3", ask="4", exchange_time=time.time())
            return (await self.quote_after(book)).book is book

        self.assertFalse(await is_used())
        unused = 1
        while not await is_used():
            unused += 1
            self.assertLess(unused, 100, "The prices never come back.")
            await asyncio.sleep(0.05)
        self.assertLess(self.connector._last_good_quote(self.PAIR).age, 1.0)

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
        may_go_on = asyncio.Event()

        async def wait(delay):
            await may_go_on.wait()

        self.patch(OrderBookTracker, "_sleep", AsyncMock(side_effect=wait))
        tracker = self.connector.order_book_tracker
        await self.connector.start_network()
        # The first pair has its book, and the first poll found no price for the other one.
        await self.until(lambda: self.PAIR in tracker.order_books and self.connector.trading_rules)
        await self.until(lambda: tracker.data_source._shown_quotes.get(self.OTHER_PAIR, "not yet") is None)
        self.stand_in.set_quote(self.OTHER_PAIR, 5, 6)
        may_go_on.set()
        await self.until(lambda: tracker.ready and tracker._order_book_snapshot_stream.empty())
        await asyncio.sleep(0.1)
        self.assertEqual(6, self.ask_price(self.OTHER_PAIR))

    async def test_a_book_is_up_to_date_also_before_the_other_pairs_have_theirs(self):
        may_go_on = asyncio.Event()

        async def wait(delay):
            await may_go_on.wait()

        self.patch(OrderBookTracker, "_sleep", AsyncMock(side_effect=wait))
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
        self.stand_in.drop_next_request(PlainDialect.QUOTES_PATH)
        await self.until(lambda: not self.stand_in._faults)
        asked = len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH))
        self.stand_in.set_quote(self.PAIR, 200, 201)
        await self.until(lambda: self.connector._last_good_quote(self.PAIR).is_old)
        self.assertEqual(200.5, await self.connector._get_last_traded_price(self.PAIR))
        self.assertEqual(201, self.ask_price())
        self.assertEqual(asked + 1, len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH)))  # the poll still waits

    async def test_a_second_book_of_a_pair_does_not_hide_that_the_first_one_is_too_old(self):
        self.patch(CONSTANTS, "PRICE_MAX_AGE", 1.0)
        self.patch(CONSTANTS, "QUOTE_REQUEST_TIMEOUT", 5.0)
        self.patch(PolledOrderBookDataSource, "AGE_CHECK_INTERVAL", 60)  # nothing else looks at the book in time
        await self.start_until_ready()
        await self.until(lambda: self.ask_price() == 101)
        self.stand_in.drop_next_request(PlainDialect.QUOTES_PATH)
        await self.until(lambda: not self.stand_in._faults)
        asked = len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH))
        self.stand_in.set_quote(self.PAIR, 200, 201)
        await self.until(lambda: self.connector._last_good_quote(self.PAIR).is_old)
        self.assertEqual(101, self.ask_price())
        second = await self.connector.order_book_tracker.data_source.get_new_order_book(self.PAIR)
        self.assertIsNot(second, self.connector.get_order_book(self.PAIR))
        self.assertEqual(201, second.get_price(True))
        self.assertEqual(201, self.ask_price())
        self.assertEqual(asked + 1, len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH)))  # the poll still waits
        # This one goes too when it is too old.
        await self.until(lambda: self.connector._last_good_quote(self.PAIR).is_old)
        self.connector.order_book_tracker.data_source.update_books()
        self.assertTrue(self.ask_price().is_nan())

    async def test_another_book_that_the_tracker_has_for_a_pair_gets_its_price_without_a_poll(self):
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 60)
        self.patch(PolledOrderBookDataSource, "AGE_CHECK_INTERVAL", 0.05)
        await self.start_until_ready()
        await self.until(lambda: self.ask_price() == 101)
        self.connector.order_books[self.PAIR] = PolledOrderBook()
        self.assertTrue(self.ask_price().is_nan())
        await self.until(lambda: self.ask_price() == 101)

    async def test_a_book_that_was_emptied_by_a_stop_gets_its_price_back_without_a_poll(self):
        self.patch(CONSTANTS, "QUOTE_REQUEST_TIMEOUT", 5.0)
        self.patch(PolledOrderBookDataSource, "AGE_CHECK_INTERVAL", 0.05)
        await self.start_until_ready()
        await self.until(lambda: self.ask_price(self.OTHER_PAIR) == 6)
        await self.connector.stop_network()
        self.assertTrue(self.ask_price(self.OTHER_PAIR).is_nan())
        # After the start only the first pair has a new book. The other one waits with the one from before the stop.
        may_go_on = asyncio.Event()

        async def wait(delay):
            await may_go_on.wait()

        self.patch(OrderBookTracker, "_sleep", AsyncMock(side_effect=wait))
        self.stand_in.drop_next_request(PlainDialect.QUOTES_PATH)
        await self.connector.start_network()
        await self.until(lambda: self.ask_price(self.OTHER_PAIR) == 6, seconds=4)  # the poll waits for longer
        self.assertFalse(self.connector.order_book_tracker.ready)
        may_go_on.set()

    async def assert_a_pair_without_a_rule_has_no_price(self):
        await self.until(lambda: self.connector.ready and self.last_trade_price() == Decimal("5.25"))
        self.stand_in.dialect.pairs = [self.PAIR]
        await self.connector._update_trading_rules()
        # The exchange still gives prices for it, and the last one is young.
        self.assertFalse(self.connector._last_good_quote(self.OTHER_PAIR).is_old)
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
