"""A removed pair stays removed: no addition from before the removal brings it back, not at the next start either."""

import asyncio
import inspect
from collections import defaultdict
from decimal import Decimal
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import (
    PlainExchangeTestCase,
    PlainPolledExchange,
)
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect
from typing import Dict, List

from hummingbot.connector.utilities.polled_exchange import polled_constants as CONSTANTS


class TestARemovedPair(PlainExchangeTestCase):
    THIRD_PAIR = "THIRD-USD"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 0.05)
        self.patch(CONSTANTS, "QUOTE_REQUEST_TIMEOUT", 60.0)  # a held quote is under way until the test lets it go
        self.stand_in.dialect.pairs.append(self.THIRD_PAIR)
        self.stand_in.set_quote(self.THIRD_PAIR, 20, 21)
        self.make_connector()

    def make_connector(self, *other_pairs: str):
        """
        It has the first pair, and these. The exchange answers each request for the price of another pair alone, but each of
        these answers arrives only after an event of its own: self.held has them for each pair, in the order of the requests.
        The polls, which ask for the first pair too, go on.
        """
        self.connector = self.new_connector([self.PAIR, *other_pairs])
        request_quotes = self.connector._request_quotes
        self.held: Dict[str, List[asyncio.Event]] = defaultdict(list)
        self.is_holding = True

        async def slow_quotes(trading_pairs):
            answer = await request_quotes(trading_pairs)
            if self.is_holding and self.PAIR not in trading_pairs:
                may_arrive = asyncio.Event()
                self.held[trading_pairs[0]].append(may_arrive)
                await may_arrive.wait()
            return answer

        self.patch(self.connector, "_request_quotes", slow_quotes)

    @property
    def tracker(self):
        return self.connector.order_book_tracker

    def who(self, name: str):
        """An addition or a removal can go through the connector or to the tracker itself."""
        return {"connector": self.connector, "tracker": self.tracker}[name]

    async def begin_to_add(self, asked: str, trading_pair: str) -> asyncio.Task:
        """The exchange has answered when this returns, but the answer has not arrived."""
        requests = len(self.held[trading_pair])
        adding = asyncio.ensure_future(self.who(asked).add_trading_pair(trading_pair))
        await self.until(lambda: len(self.held[trading_pair]) == requests + 1, seconds=5)
        return adding

    async def result_of(self, adding: asyncio.Task) -> bool:
        return await asyncio.wait_for(adding, timeout=5)

    async def add_twice_and_remove(self, asked: str, removed_by: str = "connector") -> asyncio.Task:
        """
        The addition that this returns still waits for its quote, or has just been ended. A second one, through the tracker,
        has finished, and after that the pair was removed.
        """
        older = await self.begin_to_add(asked, self.OTHER_PAIR)
        newer = await self.begin_to_add("tracker", self.OTHER_PAIR)
        self.held[self.OTHER_PAIR][1].set()
        self.assertTrue(await self.result_of(newer))
        self.assertIn(self.OTHER_PAIR, self.connector.order_books)
        self.assertFalse(older.done())
        book = self.connector.order_books[self.OTHER_PAIR]  # somebody goes on holding it
        self.assertEqual([False, False], [side.empty for side in book.snapshot])
        self.assertTrue(await self.who(removed_by).remove_trading_pair(self.OTHER_PAIR))
        self.assertEqual([True, True], [side.empty for side in book.snapshot])
        return older

    def assert_these_pairs_are_there(self, *pairs: str):
        self.assertEqual(list(pairs), self.connector.trading_pairs)
        self.assertEqual(list(pairs), list(self.connector.order_books))
        self.assertEqual(list(pairs), list(self.tracker._tracking_tasks))
        self.assertEqual(list(pairs), list(self.tracker._tracking_message_queues))

    async def assert_only_the_first_pair_is_there(self):
        """Now, and also after the next polls, which ask for no other pair."""
        self.assert_these_pairs_are_there(self.PAIR)
        polls = len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH))
        await self.until(lambda: len(self.stand_in.requests_for(PlainDialect.QUOTES_PATH)) > polls + 2, seconds=5)
        self.assertEqual({"pairs": self.PAIR}, self.stand_in.requests_for(PlainDialect.QUOTES_PATH)[-1].parameters)
        self.assert_these_pairs_are_there(self.PAIR)
        self.assertEqual({}, self.connector._pairs_being_added)

    async def test_the_first_quote_of_an_older_addition_does_not_bring_the_pair_back(self):
        """The case of the finding CDX-P1-V001 is the first one."""
        for asked, removed_by in (
                ("connector", "connector"), ("connector", "tracker"), ("tracker", "connector"), ("tracker", "tracker")):
            with self.subTest(asked=asked, removed_by=removed_by):
                self.make_connector()
                await self.start_until_ready()
                older = await self.add_twice_and_remove(asked, removed_by)
                self.held[self.OTHER_PAIR][0].set()
                self.assertFalse(await self.result_of(older))
                await self.assert_only_the_first_pair_is_there()
                await self.connector.stop_network()

    async def test_a_stop_before_the_first_quote_does_not_bring_the_pair_to_the_next_start(self):
        for asked in ("connector", "tracker"):
            with self.subTest(asked=asked):
                self.make_connector()
                await self.start_until_ready()
                older = await self.add_twice_and_remove(asked)
                await self.connector.stop_network()
                self.assertEqual([self.PAIR], self.connector.trading_pairs)
                await self.start_until_ready()
                await self.assert_only_the_first_pair_is_there()
                self.held[self.OTHER_PAIR][0].set()
                self.assertFalse(await self.result_of(older))
                await self.assert_only_the_first_pair_is_there()
                await self.connector.stop_network()

    async def test_all_who_wait_for_the_older_addition_hear_of_the_removal_and_a_stop_leaves_no_task(self):
        before = asyncio.all_tasks()
        await self.start_until_ready()
        older = await self.begin_to_add("connector", self.OTHER_PAIR)
        joined = asyncio.ensure_future(self.connector.add_trading_pair(self.OTHER_PAIR))
        newer = await self.begin_to_add("tracker", self.OTHER_PAIR)
        self.held[self.OTHER_PAIR][1].set()
        self.assertTrue(await self.result_of(newer))
        self.assertTrue(await self.connector.remove_trading_pair(self.OTHER_PAIR))
        # The quote is still under way, and nobody has to wait for it.
        self.assertEqual([False, False], [await self.result_of(older), await self.result_of(joined)])
        self.assertEqual(2, len(self.held[self.OTHER_PAIR]))
        await self.connector.stop_network()
        await self.until(lambda: not asyncio.all_tasks() - before, seconds=5)

    async def test_an_addition_after_the_removal_works_while_the_old_quote_is_under_way(self):
        for asked in ("connector", "tracker"):
            for asked_later in ("connector", "tracker"):
                with self.subTest(asked=asked, asked_later=asked_later):
                    self.make_connector()
                    self.stand_in.set_quote(self.OTHER_PAIR, 5, 6)
                    await self.start_until_ready()
                    older = await self.add_twice_and_remove(asked)
                    self.stand_in.set_quote(self.OTHER_PAIR, 7, 8)
                    latest = await self.begin_to_add(asked_later, self.OTHER_PAIR)
                    self.held[self.OTHER_PAIR][0].set()
                    self.assertFalse(await self.result_of(older))
                    self.assertFalse(latest.done())
                    self.assert_these_pairs_are_there(self.PAIR)
                    self.held[self.OTHER_PAIR][2].set()
                    self.assertTrue(await self.result_of(latest))
                    self.assert_these_pairs_are_there(self.PAIR, self.OTHER_PAIR)
                    self.assertEqual({}, self.connector._pairs_being_added)
                    self.assertEqual(Decimal(8), self.connector.get_price(self.OTHER_PAIR, True))
                    # From now on each poll asks for it.
                    self.stand_in.set_quote(self.OTHER_PAIR, 9, 10)
                    await self.until(lambda: self.connector.get_price(self.OTHER_PAIR, True) == 10, seconds=5)
                    await self.connector.stop_network()

    async def test_an_old_quote_that_comes_after_the_pair_is_back_changes_nothing(self):
        await self.start_until_ready()
        older = await self.add_twice_and_remove("tracker")
        self.stand_in.set_quote(self.OTHER_PAIR, 7, 8)
        latest = await self.begin_to_add("connector", self.OTHER_PAIR)
        self.held[self.OTHER_PAIR][2].set()
        self.assertTrue(await self.result_of(latest))
        book, tracking = self.connector.order_books[self.OTHER_PAIR], self.tracker._tracking_tasks[self.OTHER_PAIR]
        self.held[self.OTHER_PAIR][0].set()
        self.assertFalse(await self.result_of(older))  # its own addition is void, although the pair is there
        self.assert_these_pairs_are_there(self.PAIR, self.OTHER_PAIR)
        self.assertIs(book, self.connector.order_books[self.OTHER_PAIR])
        self.assertIs(tracking, self.tracker._tracking_tasks[self.OTHER_PAIR])
        self.assertFalse(tracking.done())
        self.assertEqual(Decimal(8), self.connector.get_price(self.OTHER_PAIR, True))

    async def test_a_void_addition_brings_no_old_price_into_the_book_of_a_later_one(self):
        """The exchange has a price for the first request only. So no newer quote stands in the way of that one."""
        for removed_by in ("connector", "tracker"):
            with self.subTest(removed_by=removed_by):
                self.make_connector()
                self.stand_in.set_quote(self.OTHER_PAIR, 5, 6)
                await self.start_until_ready()
                older = await self.begin_to_add("tracker", self.OTHER_PAIR)
                del self.stand_in.quotes[self.OTHER_PAIR]
                newer = await self.begin_to_add("tracker", self.OTHER_PAIR)
                self.held[self.OTHER_PAIR][1].set()
                self.assertTrue(await self.result_of(newer))
                self.assertTrue(await self.who(removed_by).remove_trading_pair(self.OTHER_PAIR))
                latest = await self.begin_to_add("tracker", self.OTHER_PAIR)
                self.held[self.OTHER_PAIR][2].set()
                self.assertTrue(await self.result_of(latest))
                self.held[self.OTHER_PAIR][0].set()
                self.assertFalse(await self.result_of(older))
                self.assertIsNone(self.connector._last_good_quote(self.OTHER_PAIR))
                self.assertTrue(self.connector.get_price(self.OTHER_PAIR, True).is_nan())
                # The pair itself is there as usual.
                self.assert_these_pairs_are_there(self.PAIR, self.OTHER_PAIR)
                self.stand_in.set_quote(self.OTHER_PAIR, 7, 8)
                await self.until(lambda: self.connector.get_price(self.OTHER_PAIR, True) == 8, seconds=5)
                await self.connector.stop_network()

    async def test_a_removal_during_a_new_start_is_not_undone_by_the_start(self):
        """The book from before the stop is still there, and the start waits for the price to make the next one."""
        del self.stand_in.quotes[self.OTHER_PAIR]  # so each start has to ask for it
        for removed_by in ("connector", "tracker"):
            with self.subTest(removed_by=removed_by):
                self.make_connector(self.OTHER_PAIR)
                self.is_holding = False
                await self.start_until_ready()
                await self.connector.stop_network()
                self.is_holding = True
                await self.connector.start_network()
                await self.until(lambda: self.held[self.OTHER_PAIR], seconds=5)
                self.assertIn(self.OTHER_PAIR, self.connector.order_books)
                removing = asyncio.ensure_future(self.who(removed_by).remove_trading_pair(self.OTHER_PAIR))
                await asyncio.sleep(0.05)
                self.held[self.OTHER_PAIR][0].set()
                self.assertTrue(await self.result_of(removing))
                await self.until(lambda: self.tracker.ready, seconds=5)
                await self.assert_only_the_first_pair_is_there()
                self.is_holding = False
                self.assertTrue(await self.who(removed_by).add_trading_pair(self.OTHER_PAIR))
                self.assert_these_pairs_are_there(self.PAIR, self.OTHER_PAIR)
                await self.connector.stop_network()

    async def test_an_addition_that_was_asked_for_before_the_removal_but_begins_after_it_is_void(self):
        for asked in ("connector", "tracker"):
            with self.subTest(asked=asked):
                self.make_connector(self.OTHER_PAIR)
                self.is_holding = False
                await self.start_until_ready()
                adding = asyncio.ensure_future(self.who(asked).add_trading_pair(self.OTHER_PAIR))
                self.assertTrue(await self.connector.remove_trading_pair(self.OTHER_PAIR))
                self.assertEqual(inspect.CORO_CREATED, inspect.getcoroutinestate(adding.get_coro()))  # no step so far
                self.assertFalse(await self.result_of(adding))
                await self.assert_only_the_first_pair_is_there()
                self.assertTrue(await self.who(asked).add_trading_pair(self.OTHER_PAIR))
                self.assert_these_pairs_are_there(self.PAIR, self.OTHER_PAIR)
                await self.connector.stop_network()

    async def test_each_further_removal_of_the_same_pair_makes_the_additions_before_it_void(self):
        for asked in ("connector", "tracker"):
            with self.subTest(asked=asked):
                self.make_connector()
                await self.start_until_ready()
                for _ in range(3):
                    self.held.clear()
                    older = await self.add_twice_and_remove(asked, removed_by="tracker")
                    self.held[self.OTHER_PAIR][0].set()
                    self.assertFalse(await self.result_of(older))
                    await self.assert_only_the_first_pair_is_there()
                await self.connector.stop_network()
                await self.start_until_ready()
                await self.assert_only_the_first_pair_is_there()
                await self.connector.stop_network()

    async def test_the_removal_of_one_pair_does_not_end_the_addition_of_another_one(self):
        for asked in ("connector", "tracker"):
            with self.subTest(asked=asked):
                self.make_connector()
                await self.start_until_ready()
                third = await self.begin_to_add(asked, self.THIRD_PAIR)
                older = await self.add_twice_and_remove(asked)
                self.held[self.OTHER_PAIR][0].set()
                self.assertFalse(await self.result_of(older))
                self.assertFalse(third.done())
                self.held[self.THIRD_PAIR][0].set()
                self.assertTrue(await self.result_of(third))
                self.assert_these_pairs_are_there(self.PAIR, self.THIRD_PAIR)
                self.assertEqual({}, self.connector._pairs_being_added)
                self.assertEqual(Decimal(21), self.connector.get_price(self.THIRD_PAIR, True))
                await self.connector.stop_network()

    async def test_a_stop_keeps_the_other_pair_for_the_next_start_but_not_the_removed_one(self):
        await self.start_until_ready()
        third = await self.begin_to_add("connector", self.THIRD_PAIR)
        older = await self.add_twice_and_remove("connector")
        await self.connector.stop_network()
        self.assertEqual([False, False], [await self.result_of(older), await self.result_of(third)])
        self.assertEqual([self.PAIR, self.THIRD_PAIR], self.connector.trading_pairs)
        self.is_holding = False
        await self.start_until_ready()
        self.assert_these_pairs_are_there(self.PAIR, self.THIRD_PAIR)
        await self.until(lambda: self.connector.get_price(self.THIRD_PAIR, True) == 21, seconds=5)

    async def test_a_removal_that_fails_makes_no_addition_void(self):
        for asked in ("connector", "tracker"):
            with self.subTest(asked=asked):
                self.make_connector()
                await self.start_until_ready()
                adding = await self.begin_to_add(asked, self.OTHER_PAIR)
                self.assertFalse(await self.connector.remove_trading_pair(self.OTHER_PAIR))  # it is not there yet
                self.held[self.OTHER_PAIR][0].set()
                self.assertTrue(await self.result_of(adding))
                self.assert_these_pairs_are_there(self.PAIR, self.OTHER_PAIR)
                await self.connector.stop_network()

    async def test_who_has_waited_since_before_the_start_does_not_bring_the_pair_back(self):
        """Such a caller looks only now and then. In between the pair can have come and gone, or even be back."""
        for is_back in (False, True):
            with self.subTest(is_back=is_back):
                self.make_connector()
                self.is_holding = False
                sleep, may_look = self.connector._sleep, asyncio.Event()

                async def sleep_until_it_may_look(delay):
                    if delay == 0.1:  # only who adds a pair through the connector waits like this
                        await may_look.wait()
                    else:
                        await sleep(delay)

                self.patch(self.connector, "_sleep", sleep_until_it_may_look)
                early = asyncio.ensure_future(self.connector.add_trading_pair(self.OTHER_PAIR))
                await asyncio.sleep(0)  # now it waits for the start
                await self.start_until_ready()
                self.assertTrue(await self.tracker.add_trading_pair(self.OTHER_PAIR))
                self.assertTrue(await self.connector.remove_trading_pair(self.OTHER_PAIR))
                if is_back:
                    self.assertTrue(await self.connector.add_trading_pair(self.OTHER_PAIR))
                self.assertFalse(early.done())
                may_look.set()
                self.assertFalse(await self.result_of(early))
                if is_back:
                    self.assert_these_pairs_are_there(self.PAIR, self.OTHER_PAIR)
                else:
                    await self.assert_only_the_first_pair_is_there()
                await self.connector.stop_network()
