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
        # Also if the exchange calls its prices newer.
        for slow_time, later_time in ((None, None), (0, 0), (1, 0), (1, None)):
            with self.subTest(slow_time=slow_time, later_time=later_time):
                self.connector._last_quotes.clear()
                request, may_answer = await self.start_slow_request(100, slow_time)
                self.passed += 2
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
        await self.until(lambda: tracker.data_source._shown.get(self.OTHER_PAIR) == (None, None))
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

    async def test_a_removed_pair_shows_no_price(self):
        self.patch(CONSTANTS, "QUOTE_REQUEST_TIMEOUT", 5.0)
        await self.start_until_ready()
        await self.until(lambda: self.ask_price(self.OTHER_PAIR) == 6 and self.last_trade_price() == Decimal("5.25"))
        book = self.connector.get_order_book(self.OTHER_PAIR)  # somebody goes on holding it
        source = self.connector.order_book_tracker.data_source
        request_quotes, has_answer, may_go_on = self.connector._request_quotes, asyncio.Event(), asyncio.Event()

        async def slow_quotes(trading_pairs):
            answer = await request_quotes(trading_pairs)
            has_answer.set()
            await may_go_on.wait()
            return answer

        self.patch(self.connector, "_request_quotes", slow_quotes)
        await has_answer.wait()  # with a price for both pairs
        self.assertTrue(await self.connector.remove_trading_pair(self.OTHER_PAIR))
        for is_answered in (False, True):
            with self.subTest(is_answered=is_answered):
                self.assertNotIn(self.OTHER_PAIR, self.connector.order_books)
                self.assertEqual([True, True], [side.empty for side in book.snapshot])
                self.assertTrue(math.isnan(book.last_trade_price))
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
        self.stand_in.set_quote(self.OTHER_PAIR, 7, 8)
        self.assertTrue(await self.connector.add_trading_pair(self.OTHER_PAIR))
        self.assertEqual(8, self.ask_price(self.OTHER_PAIR))

    async def test_every_place_takes_the_price_from_the_same_quote(self):
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 60)
        self.patch(CONSTANTS, "QUOTE_REQUEST_TIMEOUT", 5.0)
        await self.start_until_ready()
        await self.until(lambda: self.ask_price(self.OTHER_PAIR) == 6)
        source, pair = self.connector.order_book_tracker.data_source, self.OTHER_PAIR

        async def prices():
            return [
                await self.connector._get_last_traded_price(pair), (await source.get_last_traded_prices([pair]))[pair],
                (await source.get_new_order_book(pair)).get_price(True), self.ask_price(pair), self.last_trade_price()]

        # The exchange has other prices by now, but nobody asks as long as the quote is good.
        self.stand_in.set_quote(pair, 7, 8, last="7.5")
        asked = len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH))
        self.assertEqual([5.25, 5.25, 6, 6, Decimal("5.25")], await prices())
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
        self.assertEqual([7.5, 7.5, 8, 8, Decimal("7.5")], await prices())
        self.assertEqual(asked + 1, len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH)))
