"""The life of a connector that only asks: how it starts, when it is ready, how often it asks, and what is left when it stops."""

import asyncio
from decimal import Decimal
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import (
    PlainExchangeTestCase,
    PlainPolledExchange,
)
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect
from unittest.mock import AsyncMock, patch

from hummingbot.connector.exchange.paper_trade.paper_trade_exchange import PaperTradeExchange
from hummingbot.connector.utilities.polled_exchange import polled_constants as CONSTANTS, polled_errors
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    PolledAnswerIncompleteError,
    PolledRefusalError,
)
from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import PolledExchangeBase
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.network_iterator import NetworkStatus


class TestStartAndStop(PlainExchangeTestCase):
    async def test_the_connector_becomes_ready_without_any_stream(self):
        self.assertFalse(self.connector.ready)
        await self.start_until_ready()
        self.assertEqual({True}, set(self.connector.status_dict.values()))
        self.assertIsNone(self.connector._user_stream_tracker)
        self.assertIsNone(self.connector._user_stream_tracker_task)
        self.assertIsNone(self.connector._create_user_stream_data_source())
        self.assertFalse(self.connector.is_public_ws_connected)
        self.assertEqual(
            {("GET", PlainDialect.PAIRS_PATH), ("GET", PlainDialect.QUOTES_PATH), ("GET", PlainDialect.BALANCES_PATH)},
            {(request.method, request.path) for request in self.stand_in.requests})

    async def test_it_is_not_ready_before_the_balances_could_be_read_once(self):
        self.stand_in.refuse_next(PlainDialect.BALANCES_PATH, 500, "INTERNAL")
        await self.connector.start_network()
        await self.one_status_pass()
        self.assertEqual(1, len(self.stand_in.requests_for(PlainDialect.BALANCES_PATH)))
        self.assertFalse(self.connector.status_dict["user_stream_initialized"])
        await self.one_status_pass()
        self.assertTrue(self.connector.status_dict["user_stream_initialized"])
        # A later error does not take it back.
        self.stand_in.refuse_next(PlainDialect.BALANCES_PATH, 500, "INTERNAL")
        await self.one_status_pass()
        self.assertTrue(self.connector.status_dict["user_stream_initialized"])
        await self.until(lambda: self.connector.ready)

    async def test_it_is_not_ready_while_the_exchange_refuses_the_key(self):
        await self.start_until_ready()
        secret = self.stand_in.dialect.secret
        self.stand_in.dialect.secret = "FAKE-SECRET-another-one"
        await self.one_status_pass()
        self.assertFalse(self.connector.ready)
        self.assertEqual(
            ["account_balance"], [name for name, is_ready in self.connector.status_dict.items() if not is_ready])
        self.assertEqual(Decimal(1000), self.connector.get_balance("USD"))
        # The key is good again. But another error says nothing about it, so the refusal still counts.
        self.stand_in.dialect.secret = secret
        self.stand_in.refuse_next(PlainDialect.BALANCES_PATH, 500, "INTERNAL")
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            await self.one_status_pass()
        self.assertIn("Failed to update balances. Error: HTTP 500", "\n".join(logs.output))
        self.assertFalse(self.connector.ready)
        await self.one_status_pass()
        self.assertTrue(self.connector.ready)

    async def test_a_normal_start_warns_of_no_missing_price(self):
        """The order books are empty until the trading rules are there. That is no news."""
        with self.assertNoLogs(self.connector._orderbook_ds.logger(), level="INFO"):
            await self.start_until_ready()
            await self.until(lambda: self.connector.get_price(self.OTHER_PAIR, True) == 6)

    async def test_an_amount_that_is_no_number_is_no_balance(self):
        for total, available in (("Infinity", 1), (1, "Infinity"), ("NaN", 1), (1, "NaN")):
            with self.subTest(total=total, available=available):
                self.stand_in.set_balance("COIN", total, available)
                with self.assertRaises(PolledAnswerIncompleteError):
                    await self.connector._update_balances()
                self.assertFalse(self.connector.status_dict["user_stream_initialized"])
                self.assertEqual({}, self.connector.get_all_balances())
        self.stand_in.set_balance("COIN", 3, 2)
        await self.connector._update_balances()
        self.assertTrue(self.connector.status_dict["user_stream_initialized"])
        # Nothing of a wrong answer is taken, neither the good amounts nor one of the two maps.
        self.stand_in.set_balance("USD", 1, 1)
        self.stand_in.set_balance("COIN", 5, "Infinity")
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.connector._update_balances()
        self.assertEqual({"USD": Decimal(1000), "COIN": Decimal(3)}, self.connector.get_all_balances())
        self.assertEqual({"USD": Decimal(900), "COIN": Decimal(2)}, self.connector.available_balances)

    async def test_the_balances_are_the_ones_of_the_last_answer(self):
        await self.connector._update_balances()
        self.assertEqual({"USD": Decimal(1000), "COIN": Decimal(3)}, self.connector.get_all_balances())
        self.assertEqual(Decimal(900), self.connector.get_available_balance("USD"))
        del self.stand_in.balances["COIN"]
        self.stand_in.set_balance("USD", "10.5", "0.25")
        await self.connector._update_balances()
        self.assertEqual({"USD": Decimal("10.5")}, self.connector.get_all_balances())
        self.assertEqual({"USD": Decimal("0.25")}, self.connector.available_balances)

    async def test_without_trading_it_is_ready_without_asking_for_the_account(self):
        self.connector = self.new_connector([self.PAIR], trading_required=False)
        await self.connector.start_network()
        self.assertFalse(self.connector.status_dict["trading_rule_initialized"])
        await self.until(lambda: self.connector.ready)
        # Each price is rounded to the price step of its pair, so it cannot be read without the trading rules.
        self.assertEqual(Decimal(101), self.connector.get_price(self.PAIR, True))
        self.assertEqual(Decimal("100.5"), self.connector.get_mid_price(self.PAIR))
        self.assertEqual([], self.stand_in.requests_for(PlainDialect.BALANCES_PATH))

    async def test_the_network_check_asks_the_exchange(self):
        self.assertEqual(NetworkStatus.CONNECTED, await self.connector.check_network())
        self.stand_in.refuse_next(PlainDialect.PAIRS_PATH, 503, "BUSY")
        self.assertEqual(NetworkStatus.NOT_CONNECTED, await self.connector.check_network())

    async def test_stopping_leaves_no_task_even_while_a_request_is_under_way(self):
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 0.05)
        before = asyncio.all_tasks()
        await self.start_until_ready()
        self.assertGreater(len(asyncio.all_tasks() - before), 5)
        self.stand_in.drop_next_request(PlainDialect.QUOTES_PATH)
        await self.until(lambda: not self.stand_in._faults)
        await self.connector.stop_network()
        await self.until(lambda: not asyncio.all_tasks() - before)
        asked = len(self.stand_in.requests)
        await asyncio.sleep(0.3)
        self.assertEqual(asked, len(self.stand_in.requests))

    async def test_stopping_leaves_no_task_of_a_pair_that_is_being_added(self):
        self.patch(CONSTANTS, "QUOTE_REQUEST_TIMEOUT", 0.5)
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 60)
        self.connector = self.new_connector([self.PAIR])
        before = asyncio.all_tasks()
        await self.start_until_ready()
        self.stand_in.drop_next_request(PlainDialect.QUOTES_PATH)
        adding = asyncio.ensure_future(self.connector.add_trading_pair(self.OTHER_PAIR))
        await self.until(lambda: not self.stand_in._faults)
        self.assertEqual({"pairs": self.OTHER_PAIR}, self.stand_in.requests[-1].parameters)
        await self.connector.stop_network()
        self.assertFalse(await adding)
        await asyncio.sleep(0.7)  # by now the request has timed out
        self.assertEqual(set(), asyncio.all_tasks() - before)
        self.assertNotIn(self.OTHER_PAIR, self.connector.order_books)
        # The next start has it from the beginning.
        await self.start_until_ready()
        self.assertEqual(Decimal(6), self.connector.get_price(self.OTHER_PAIR, True))

    async def add_a_pair_twice_at_once(self):
        """The first request for its prices gets no answer. A second one would get one before the first has timed out."""
        self.patch(CONSTANTS, "QUOTE_REQUEST_TIMEOUT", 0.5)
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 60)
        self.connector = self.new_connector([self.PAIR])
        before = asyncio.all_tasks()
        await self.start_until_ready()
        self.stand_in.drop_next_request(PlainDialect.QUOTES_PATH)
        first = asyncio.ensure_future(self.connector.add_trading_pair(self.OTHER_PAIR))
        await self.until(lambda: not self.stand_in._faults)
        second = asyncio.ensure_future(self.connector.add_trading_pair(self.OTHER_PAIR))
        await asyncio.sleep(0.1)
        return before, first, second

    async def test_adding_a_pair_twice_at_once_leaves_no_task_after_a_stop(self):
        before, first, second = await self.add_a_pair_twice_at_once()
        self.assertEqual([True, True], await asyncio.gather(first, second))
        self.assertIn(self.OTHER_PAIR, self.connector.order_books)
        self.assertEqual(
            1, sum(request.parameters.get("pairs") == self.OTHER_PAIR for request in self.stand_in.requests))
        self.assertEqual({}, self.connector._pairs_being_added)
        self.assertFalse(await self.connector.add_trading_pair(self.OTHER_PAIR))  # it is there already
        await self.connector.stop_network()
        await self.until(lambda: not asyncio.all_tasks() - before, seconds=5)

    async def test_who_gives_up_adding_a_pair_does_not_end_it_for_another_one(self):
        before, first, second = await self.add_a_pair_twice_at_once()
        first.cancel()
        self.assertTrue(await second)
        self.assertTrue(first.cancelled())
        self.assertIn(self.OTHER_PAIR, self.connector.order_books)
        await self.connector.stop_network()
        await self.until(lambda: not asyncio.all_tasks() - before, seconds=5)

    async def test_a_pair_can_be_added_before_the_network_starts(self):
        self.connector = self.new_connector([self.PAIR])
        adding = asyncio.ensure_future(self.connector.add_trading_pair(self.OTHER_PAIR))
        await asyncio.sleep(0.05)
        await self.start_until_ready()  # it begins with a stop, which must not end the wait
        self.assertTrue(await adding)
        self.assertEqual(Decimal(6), self.connector.get_price(self.OTHER_PAIR, True))

    async def test_who_gives_up_adding_a_pair_before_the_start_leaves_nothing_behind(self):
        self.connector = self.new_connector([self.PAIR])
        before = asyncio.all_tasks()
        adding = asyncio.ensure_future(self.connector.add_trading_pair(self.OTHER_PAIR))
        await asyncio.sleep(0.05)
        adding.cancel()
        await asyncio.gather(adding, return_exceptions=True)
        self.assertTrue(adding.cancelled())
        self.assertEqual(set(), asyncio.all_tasks() - before)
        # The next start does not add it after all.
        await self.start_until_ready()
        await asyncio.sleep(0.2)
        self.assertEqual([self.PAIR], self.connector.trading_pairs)
        self.assertEqual([self.PAIR], list(self.connector.order_books))

    async def test_who_gives_up_adding_a_pair_before_the_start_does_not_end_it_for_the_others(self):
        self.connector = self.new_connector([self.PAIR])
        callers = []
        for _ in range(3):  # they look at different times whether the start is over
            callers.append(asyncio.ensure_future(self.connector.add_trading_pair(self.OTHER_PAIR)))
            await asyncio.sleep(0.03)
        callers[0].cancel()
        await self.start_until_ready()
        self.assertEqual([True, True], await asyncio.gather(*callers[1:]))
        self.assertTrue(callers[0].cancelled())
        self.assertEqual([self.PAIR, self.OTHER_PAIR], self.connector.trading_pairs)
        self.assertEqual([self.PAIR, self.OTHER_PAIR], list(self.connector.order_book_tracker._tracking_tasks))

    async def test_stopping_during_the_start_ends_the_wait_of_a_pair_that_is_being_added(self):
        self.connector = self.new_connector([self.PAIR])
        before = asyncio.all_tasks()
        may_go_on = self.hold_the_start()
        await self.connector.start_network()
        await self.until(lambda: self.PAIR in self.connector.order_books)
        adding = asyncio.ensure_future(self.connector.add_trading_pair(self.OTHER_PAIR))
        await asyncio.sleep(0.05)
        self.assertFalse(adding.done())
        await self.connector.stop_network()
        self.assertFalse(await asyncio.wait_for(adding, timeout=5))
        await self.until(lambda: not asyncio.all_tasks() - before, seconds=5)
        # The next start does not add it after all.
        may_go_on.set()
        await self.start_until_ready()
        self.assertEqual([self.PAIR], self.connector.trading_pairs)
        self.assertEqual([self.PAIR], list(self.connector.order_books))

    async def test_a_new_start_right_after_a_stop_does_not_add_a_pair_that_waited_before_it(self):
        """The one who waits looks only now and then, and finds a network that runs both times."""
        for waits_before_the_first_start in (False, True):
            with self.subTest(waits_before_the_first_start=waits_before_the_first_start):
                self.connector = self.new_connector([self.PAIR])
                may_go_on = self.hold_the_start()
                if not waits_before_the_first_start:
                    await self.connector.start_network()
                adding = asyncio.ensure_future(self.connector.add_trading_pair(self.OTHER_PAIR))
                await asyncio.sleep(0)  # now it waits, and nothing below lets it look before the new start
                if waits_before_the_first_start:
                    await self.connector.start_network()
                await self.connector.stop_network()
                await self.connector.start_network()
                self.assertFalse(adding.done())
                may_go_on.set()
                self.assertFalse(await asyncio.wait_for(adding, timeout=5))
                await self.until(lambda: self.connector.order_book_tracker.ready)
                self.assertEqual([self.PAIR], self.connector.trading_pairs)
                self.assertEqual([self.PAIR], list(self.connector.order_books))
                await self.connector.stop_network()

    async def test_a_pair_that_was_just_added_can_be_removed_and_added_again_at_once(self):
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 60)
        self.connector = self.new_connector([self.PAIR])
        await self.start_until_ready()
        await self.connector._get_last_traded_price(self.OTHER_PAIR)  # so the first addition has to wait for no request
        first = asyncio.ensure_future(self.connector.add_trading_pair(self.OTHER_PAIR))
        for _ in range(20):
            if self.OTHER_PAIR in self.connector.order_books:
                break
            await asyncio.sleep(0)
        self.assertFalse(first.done())  # the pair is there, but the one who asked for it does not know yet

        async def ask_once_more():
            await first
            return await self.connector.add_trading_pair(self.OTHER_PAIR)

        third = asyncio.ensure_future(ask_once_more())
        self.assertTrue(await self.connector.remove_trading_pair(self.OTHER_PAIR))
        self.assertNotIn(self.OTHER_PAIR, self.connector.trading_pairs)
        self.assertTrue(await self.connector.add_trading_pair(self.OTHER_PAIR))
        self.assertEqual([self.PAIR, self.OTHER_PAIR], self.connector.trading_pairs)
        self.assertEqual([self.PAIR, self.OTHER_PAIR], list(self.connector.order_book_tracker._tracking_tasks))
        self.assertEqual(Decimal(6), self.connector.get_price(self.OTHER_PAIR, True))
        # The removal came before the first caller knew, so its addition is void. The end of that one did not hide the second
        # addition: the third caller has waited for that.
        self.assertEqual([False, True], await asyncio.gather(first, third))
        self.assertEqual(
            2, sum(request.parameters.get("pairs") == self.OTHER_PAIR for request in self.stand_in.requests))
        self.assertEqual({}, self.connector._pairs_being_added)

    async def test_a_pair_that_waits_for_the_start_to_be_removed_goes_with_a_stop(self):
        self.hold_the_start()
        await self.connector.start_network()
        await self.until(lambda: self.PAIR in self.connector.order_books)
        removing = asyncio.ensure_future(self.connector.remove_trading_pair(self.PAIR))
        await asyncio.sleep(0.2)
        self.assertFalse(removing.done())
        await self.connector.stop_network()
        self.assertTrue(await asyncio.wait_for(removing, timeout=5))
        self.assertEqual([self.OTHER_PAIR], self.connector.trading_pairs)

    async def test_it_can_start_again_after_a_stop(self):
        await self.start_until_ready()
        await self.connector.stop_network()
        self.assertFalse(self.connector.ready)
        await self.start_until_ready()

    async def test_the_listener_for_the_account_waits_until_it_is_cancelled(self):
        listener = asyncio.ensure_future(self.connector._user_stream_event_listener())
        await asyncio.sleep(0.05)
        self.assertFalse(listener.done())
        listener.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await listener


class TestAddingAPair(PlainExchangeTestCase):
    """What an addition leaves behind when nobody waits for it any more, or when only the order book tracker was stopped."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 0.05)
        self.connector = self.new_connector([self.PAIR])

    def hold_first_quotes(self):
        """
        The exchange answers each request for the prices of a new pair, but the answer arrives only after the event that
        this returns. The polls for the first pair go on. self.held has the pairs of the requests that were held.
        """
        request_quotes, may_go_on = self.connector._request_quotes, asyncio.Event()
        self.held = []

        async def slow_quotes(trading_pairs):
            answer = await request_quotes(trading_pairs)
            if trading_pairs != [self.PAIR]:
                self.held.extend(trading_pairs)
                await may_go_on.wait()
            return answer

        self.patch(self.connector, "_request_quotes", slow_quotes)
        return may_go_on

    def assert_only_the_first_pair_is_there(self, tasks):
        self.assertEqual([self.PAIR], self.connector.trading_pairs)
        self.assertEqual([self.PAIR], list(self.connector.order_books))
        self.assertEqual(tasks, list(self.connector.order_book_tracker._tracking_tasks))
        self.assertEqual({}, self.connector._pairs_being_added)

    async def test_an_addition_whose_only_caller_was_cancelled_leaves_no_entry(self):
        may_go_on = self.hold_first_quotes()
        await self.start_until_ready()
        adding = asyncio.ensure_future(self.connector.add_trading_pair(self.OTHER_PAIR))
        await self.until(lambda: self.held)
        adding.cancel()
        await asyncio.gather(adding, return_exceptions=True)
        self.assertTrue(adding.cancelled())
        self.assertEqual([self.OTHER_PAIR], list(self.connector._pairs_being_added))  # it goes on
        may_go_on.set()
        await self.until(lambda: self.OTHER_PAIR in self.connector.order_books, seconds=5)
        await self.until(lambda: not self.connector._pairs_being_added, seconds=5)
        self.assertEqual(Decimal(6), self.connector.get_price(self.OTHER_PAIR, True))

    async def test_ten_additions_whose_callers_were_cancelled_leave_no_entry(self):
        pairs = [f"COIN{number}-USD" for number in range(10)]
        self.stand_in.dialect.pairs += pairs
        for trading_pair in pairs:
            self.stand_in.set_quote(trading_pair, 5, 6)
        may_go_on = self.hold_first_quotes()
        before = asyncio.all_tasks()
        await self.start_until_ready()
        callers = [asyncio.ensure_future(self.connector.add_trading_pair(trading_pair)) for trading_pair in pairs]
        await self.until(lambda: len(self.held) == 10)
        for caller in callers:
            caller.cancel()
        await asyncio.gather(*callers, return_exceptions=True)
        self.assertEqual([True] * 10, [caller.cancelled() for caller in callers])
        self.assertEqual(pairs, list(self.connector._pairs_being_added))
        may_go_on.set()
        await self.until(lambda: len(self.connector.order_books) == 11, seconds=5)
        await self.until(lambda: not self.connector._pairs_being_added, seconds=5)
        self.assertEqual({self.PAIR, *pairs}, set(self.connector.order_book_tracker._tracking_tasks))
        await self.connector.stop_network()
        await self.until(lambda: not asyncio.all_tasks() - before, seconds=5)

    async def test_an_addition_that_a_stop_ends_before_its_first_step_leaves_no_entry(self):
        await self.start_until_ready()
        adding = asyncio.ensure_future(self.connector.add_trading_pair(self.OTHER_PAIR))
        await asyncio.sleep(0)
        self.assertEqual([self.OTHER_PAIR], list(self.connector._pairs_being_added))  # its task has not run yet
        adding.cancel()
        await self.connector.stop_network()
        await self.until(lambda: not self.connector._pairs_being_added, seconds=5)
        self.assertEqual([self.PAIR], list(self.connector.order_books))
        # The next start does not add it after all.
        self.assertEqual([self.PAIR], self.connector.trading_pairs)
        await self.start_until_ready()
        self.assert_only_the_first_pair_is_there(tasks=[self.PAIR])

    async def test_a_stop_of_paper_trading_before_the_first_step_of_an_addition_ends_it(self):
        for name in ("tracker", "connector"):
            for starts_again in (False, True):
                with self.subTest(asked=name, starts_again=starts_again):
                    self.connector = self.new_connector([self.PAIR])
                    tracker, before = self.connector.order_book_tracker, asyncio.all_tasks()
                    paper = PaperTradeExchange(tracker, PlainPolledExchange, "plain_polled")
                    await paper.start_network()
                    await self.until(lambda: tracker.ready)
                    asked = len(self.stand_in.requests)
                    if name == "tracker":
                        adding = asyncio.ensure_future(tracker.add_trading_pair(self.OTHER_PAIR))
                    else:
                        adding = asyncio.ensure_future(self.connector.add_trading_pair(self.OTHER_PAIR))
                        await asyncio.sleep(0)
                        self.assertEqual([self.OTHER_PAIR], list(self.connector._pairs_being_added))  # its task waits
                    await paper.stop_network()
                    if starts_again:
                        await paper.start_network()
                    self.assertFalse(await asyncio.wait_for(adding, timeout=5))
                    if starts_again:
                        await self.until(lambda: tracker.ready)
                    self.assert_only_the_first_pair_is_there(tasks=[self.PAIR] if starts_again else [])
                    self.assertNotIn(
                        self.OTHER_PAIR, [request.parameters.get("pairs") for request in self.stand_in.requests[asked:]])
                    await paper.stop_network()
                    await self.until(lambda: not asyncio.all_tasks() - before, seconds=5)

    async def test_who_asks_the_tracker_itself_waits_for_the_first_start_but_not_over_a_stop(self):
        tracker = self.connector.order_book_tracker
        paper = PaperTradeExchange(tracker, PlainPolledExchange, "plain_polled")
        may_go_on = self.hold_the_start()
        adding = asyncio.ensure_future(tracker.add_trading_pair(self.OTHER_PAIR))
        await asyncio.sleep(0.05)
        await paper.start_network()  # it begins with a stop, which must not end the wait
        await self.until(lambda: self.PAIR in tracker.order_books)
        await asyncio.sleep(0.2)
        self.assertFalse(adding.done())
        await paper.stop_network()
        self.assertFalse(await asyncio.wait_for(adding, timeout=5))
        self.assert_only_the_first_pair_is_there(tasks=[])
        adding = asyncio.ensure_future(tracker.add_trading_pair(self.OTHER_PAIR))
        await asyncio.sleep(0.05)
        may_go_on.set()
        await paper.start_network()
        self.assertTrue(await asyncio.wait_for(adding, timeout=5))
        self.assertEqual(6, paper.order_books[self.OTHER_PAIR].get_price(True))
        await paper.stop_network()

    async def test_who_asks_after_a_new_start_does_not_wait_for_an_addition_from_before(self):
        tracker = self.connector.order_book_tracker
        paper = PaperTradeExchange(tracker, PlainPolledExchange, "plain_polled")
        request_quotes, answers = self.connector._request_quotes, []

        async def slow_quotes(trading_pairs):
            answer = await request_quotes(trading_pairs)
            if trading_pairs == [self.OTHER_PAIR]:  # each request for the new pair waits for an event of its own
                answers.append(asyncio.Event())
                await answers[-1].wait()
            return answer

        self.patch(self.connector, "_request_quotes", slow_quotes)
        await paper.start_network()
        await self.until(lambda: tracker.ready)
        older = asyncio.ensure_future(self.connector.add_trading_pair(self.OTHER_PAIR))
        await self.until(lambda: len(answers) == 1, seconds=5)
        await paper.stop_network()
        await paper.start_network()
        await self.until(lambda: tracker.ready)
        newer = asyncio.ensure_future(self.connector.add_trading_pair(self.OTHER_PAIR))
        await self.until(lambda: len(answers) == 2, seconds=5)
        entry = self.connector._pairs_being_added[self.OTHER_PAIR]
        answers[0].set()
        self.assertFalse(await asyncio.wait_for(older, timeout=5))
        # The end of the older one takes nothing from the newer one.
        self.assertFalse(newer.done())
        self.assertIs(entry, self.connector._pairs_being_added.get(self.OTHER_PAIR))
        self.assertEqual([self.PAIR], list(self.connector.order_books))
        answers[1].set()
        self.assertTrue(await asyncio.wait_for(newer, timeout=5))
        self.assertEqual({}, self.connector._pairs_being_added)
        self.assertEqual(6, paper.order_books[self.OTHER_PAIR].get_price(True))
        await paper.stop_network()

    async def test_a_stop_of_the_network_does_not_keep_a_pair_that_a_stop_of_paper_trading_has_ended(self):
        paper = PaperTradeExchange(self.connector.order_book_tracker, PlainPolledExchange, "plain_polled")
        may_go_on = self.hold_first_quotes()
        await paper.start_network()
        await self.until(lambda: paper.ready)
        adding = asyncio.ensure_future(self.connector.add_trading_pair(self.OTHER_PAIR))
        await self.until(lambda: self.held)
        await paper.stop_network()
        await self.connector.stop_network()
        may_go_on.set()
        self.assertFalse(await asyncio.wait_for(adding, timeout=5))
        self.assert_only_the_first_pair_is_there(tasks=[])

    async def test_a_removed_pair_that_the_tracker_itself_adds_again_has_its_price_without_a_poll(self):
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 60)
        self.connector = self.new_connector([self.PAIR, self.OTHER_PAIR])
        tracker = self.connector.order_book_tracker
        paper = PaperTradeExchange(tracker, PlainPolledExchange, "plain_polled")
        await paper.start_network()
        await self.until(lambda: paper.ready and paper.get_price(self.OTHER_PAIR, True) == 6)
        self.assertTrue(await self.connector.remove_trading_pair(self.OTHER_PAIR))
        self.stand_in.set_quote(self.OTHER_PAIR, 7, 8)
        self.assertTrue(await tracker.add_trading_pair(self.OTHER_PAIR))
        self.assertEqual(8, paper.order_books[self.OTHER_PAIR].get_price(True))
        await paper.stop_network()

    async def test_a_removed_pair_gets_no_price_from_an_addition_that_a_stop_has_ended(self):
        for name in ("tracker", "connector"):
            with self.subTest(asked=name):
                self.connector = self.new_connector([self.PAIR, self.OTHER_PAIR])
                tracker, before = self.connector.order_book_tracker, asyncio.all_tasks()
                asked = tracker if name == "tracker" else self.connector
                paper = PaperTradeExchange(tracker, PlainPolledExchange, "plain_polled")
                await paper.start_network()
                await self.until(lambda: paper.ready)
                self.assertTrue(await self.connector.remove_trading_pair(self.OTHER_PAIR))
                may_go_on = self.hold_first_quotes()
                adding = asyncio.ensure_future(asked.add_trading_pair(self.OTHER_PAIR))
                await self.until(lambda: self.held)
                await paper.stop_network()
                may_go_on.set()
                self.assertFalse(await asyncio.wait_for(adding, timeout=5))
                self.assertIsNone(self.connector._last_good_quote(self.OTHER_PAIR))
                with self.assertRaises(PolledAnswerIncompleteError):
                    await self.connector._get_last_traded_price(self.OTHER_PAIR)
                # An addition that is not stopped brings it back.
                await paper.start_network()
                await self.until(lambda: tracker.ready)
                self.assertTrue(await asked.add_trading_pair(self.OTHER_PAIR))
                self.assertEqual(6, paper.order_books[self.OTHER_PAIR].get_price(True))
                self.assertEqual(5.25, await self.connector._get_last_traded_price(self.OTHER_PAIR))
                await paper.stop_network()
                await self.until(lambda: not asyncio.all_tasks() - before, seconds=5)

    async def test_the_end_of_an_older_addition_does_not_remove_the_entry_of_a_newer_one(self):
        await self.start_until_ready()
        await self.connector._get_last_traded_price(self.OTHER_PAIR)  # so the older one has to wait for no request
        caller = asyncio.ensure_future(self.connector.add_trading_pair(self.OTHER_PAIR))
        older = None
        for _ in range(20):
            older = self.connector._pairs_being_added.get(self.OTHER_PAIR)
            if older is not None and older.done():
                break
            await asyncio.sleep(0)
        # Nothing else has run since the older one ended. So its entry is still there when the newer one begins.
        self.assertTrue(older is not None and older.done())
        request_quotes, entries = self.connector._request_quotes, []

        async def slow_quotes(trading_pairs):
            if self.OTHER_PAIR in trading_pairs:
                await asyncio.sleep(0.05)  # by now nothing of the older one is left to run
                entries.append(self.connector._pairs_being_added.get(self.OTHER_PAIR))
            return await request_quotes(trading_pairs)

        self.patch(self.connector, "_request_quotes", slow_quotes)
        self.assertTrue(await self.connector.remove_trading_pair(self.OTHER_PAIR))
        self.assertTrue(await self.connector.add_trading_pair(self.OTHER_PAIR))
        self.assertIsNotNone(entries[0])
        self.assertIsNot(older, entries[0])
        self.assertFalse(await caller)  # the pair was removed before this one knew that it had been added
        self.assertEqual({}, self.connector._pairs_being_added)
        self.assertEqual(Decimal(6), self.connector.get_price(self.OTHER_PAIR, True))

    async def stop_paper_trading_before_the_first_quote(self, starts_again):
        """Paper trading asks the tracker itself for a new pair. Someone can also ask the connector it was made from."""
        for name in ("tracker", "connector"):
            with self.subTest(asked=name):
                self.connector = self.new_connector([self.PAIR])
                tracker, before = self.connector.order_book_tracker, asyncio.all_tasks()
                asked = tracker if name == "tracker" else self.connector
                paper = PaperTradeExchange(tracker, PlainPolledExchange, "plain_polled")
                may_go_on = self.hold_first_quotes()
                await paper.start_network()
                await self.until(lambda: paper.ready)
                adding = asyncio.ensure_future(asked.add_trading_pair(self.OTHER_PAIR))
                await self.until(lambda: self.held)
                self.assertEqual([self.PAIR], list(paper.order_books))
                await paper.stop_network()
                if starts_again:
                    await paper.start_network()
                    await self.until(lambda: paper.ready, seconds=5)
                self.assertFalse(adding.done())
                may_go_on.set()
                self.assertFalse(await asyncio.wait_for(adding, timeout=5))
                self.assertIsNotNone(self.connector._last_good_quote(self.OTHER_PAIR))  # the quote did come
                self.assert_only_the_first_pair_is_there(tasks=[self.PAIR] if starts_again else [])
                if starts_again:
                    polls = len(self.stand_in.requests)
                    await self.until(lambda: len(self.stand_in.requests) > polls + 2)
                    self.assertEqual({"pairs": self.PAIR}, self.stand_in.requests[-1].parameters)
                    self.assert_only_the_first_pair_is_there(tasks=[self.PAIR])
                    # The tracker that runs now takes the pair, if it is asked itself.
                    self.assertTrue(await asked.add_trading_pair(self.OTHER_PAIR))
                    self.assertEqual(6, paper.order_books[self.OTHER_PAIR].get_price(True))
                    await paper.stop_network()
                await self.until(lambda: not asyncio.all_tasks() - before, seconds=5)

    async def test_a_stop_of_paper_trading_before_the_first_quote_leaves_nothing_of_the_pair(self):
        await self.stop_paper_trading_before_the_first_quote(starts_again=False)

    async def test_a_new_start_of_paper_trading_before_the_first_quote_does_not_bring_the_pair(self):
        await self.stop_paper_trading_before_the_first_quote(starts_again=True)

    async def test_two_who_ask_the_tracker_itself_at_once_leave_no_task_after_a_stop(self):
        tracker, before = self.connector.order_book_tracker, asyncio.all_tasks()
        paper = PaperTradeExchange(tracker, PlainPolledExchange, "plain_polled")
        may_go_on = self.hold_first_quotes()
        await paper.start_network()
        await self.until(lambda: paper.ready)
        callers = [asyncio.ensure_future(tracker.add_trading_pair(self.OTHER_PAIR)) for _ in range(2)]
        await self.until(lambda: len(self.held) == 2)
        may_go_on.set()
        self.assertEqual([True, True], await asyncio.gather(*callers))
        self.assertEqual([self.PAIR, self.OTHER_PAIR], self.connector.trading_pairs)
        await paper.stop_network()
        await self.until(lambda: not asyncio.all_tasks() - before, seconds=5)

    async def test_an_ordinary_addition_works_as_before(self):
        may_go_on = self.hold_first_quotes()
        await self.start_until_ready()
        adding = asyncio.ensure_future(self.connector.add_trading_pair(self.OTHER_PAIR))
        await self.until(lambda: self.held)
        self.assertFalse(adding.done())
        may_go_on.set()
        self.assertTrue(await asyncio.wait_for(adding, timeout=5))
        self.assertEqual({}, self.connector._pairs_being_added)
        self.assertEqual([self.PAIR, self.OTHER_PAIR], self.connector.trading_pairs)
        self.assertEqual([self.PAIR, self.OTHER_PAIR], list(self.connector.order_book_tracker._tracking_tasks))
        self.assertEqual(Decimal(6), self.connector.get_price(self.OTHER_PAIR, True))
        self.assertEqual(5.25, self.connector.get_order_book(self.OTHER_PAIR).last_trade_price)
        self.assertFalse(await self.connector.add_trading_pair(self.OTHER_PAIR))  # it is there already
        # From now on each poll asks for both.
        self.stand_in.set_quote(self.OTHER_PAIR, 7, 8)
        await self.until(lambda: self.connector.get_price(self.OTHER_PAIR, True) == 8)
        self.assertEqual(
            {"pairs": f"{self.PAIR},{self.OTHER_PAIR}"},
            self.stand_in.requests_for(PlainDialect.QUOTES_PATH)[-1].parameters)
        # Its task takes each snapshot out of the queue, and goes on until the stop.
        tracker = self.connector.order_book_tracker
        tracking, waiting = tracker._tracking_tasks[self.OTHER_PAIR], tracker._tracking_message_queues[self.OTHER_PAIR]
        snapshot = tracker.data_source._snapshot_message(self.OTHER_PAIR)
        waiting.put_nowait(snapshot)
        await self.until(lambda: not any(message is snapshot for message in waiting._queue), seconds=5)
        self.assertFalse(tracking.done())
        await self.connector.stop_network()
        await self.until(tracking.cancelled, seconds=5)

    async def test_an_addition_that_fails_leaves_nothing_and_can_be_tried_again(self):
        await self.start_until_ready()
        tracker = self.connector.order_book_tracker
        with patch.object(tracker.data_source, "get_new_order_book", AsyncMock(side_effect=ValueError("made up"))):
            with self.assertLogs(tracker.logger(), level="ERROR"):
                self.assertFalse(await self.connector.add_trading_pair(self.OTHER_PAIR))
        self.assert_only_the_first_pair_is_there(tasks=[self.PAIR])
        self.assertTrue(await self.connector.add_trading_pair(self.OTHER_PAIR))
        self.assertEqual(Decimal(6), self.connector.get_price(self.OTHER_PAIR, True))


class TestPolling(PlainExchangeTestCase):
    def moments_of_polls(self, seconds):
        """The clock of the bot ticks once a second. These are the ticks that wake the loop that asks for the orders."""
        polls = []
        for moment in range(1_000_000, 1_000_000 + seconds):
            self.connector.tick(float(moment))
            if self.connector._poll_notifier.is_set():
                polls.append(moment)
                self.connector._poll_notifier.clear()
        return polls

    async def test_the_time_between_two_order_polls_is_the_order_poll_interval(self):
        polls = self.moments_of_polls(300)
        self.assertEqual(30, len(polls))
        self.assertEqual({CONSTANTS.ORDER_POLL_INTERVAL}, {later - earlier for earlier, later in zip(polls, polls[1:])})

    async def test_another_interval_of_an_exchange_is_kept_too(self):
        self.patch(PlainPolledExchange, "ORDER_POLL_INTERVAL", 25.0)
        polls = self.moments_of_polls(300)
        self.assertEqual({25}, {later - earlier for earlier, later in zip(polls, polls[1:])})

    async def test_each_poll_asks_for_the_orders_once(self):
        ask = self.patch(self.connector, "_update_order_status", AsyncMock())
        await self.connector.start_network()
        for passes in (1, 2, 3):
            await self.one_status_pass()
            self.assertEqual(passes, ask.await_count)
            self.connector.tick(self.now + 1)
            await asyncio.sleep(0.05)
            self.assertEqual(passes, ask.await_count)

    async def test_a_balance_request_that_never_answers_does_not_stop_the_order_polls(self):
        self.patch(PlainPolledExchange, "ORDER_POLL_INTERVAL", 1.0)
        ask = self.patch(self.connector, "_update_order_status", AsyncMock())
        await self.connector.start_network()
        self.stand_in.drop_next_request(PlainDialect.BALANCES_PATH)
        # The clock of the bot runs with the real one here: it does not wait for the end of a pass.
        for polls in (1, 2, 3):
            self.now += self.connector.ORDER_POLL_INTERVAL
            self.connector.tick(self.now)
            await asyncio.sleep(self.connector.ORDER_POLL_INTERVAL)
            self.assertEqual(polls, ask.await_count)
        self.assertEqual(3, len(self.stand_in.requests_for(PlainDialect.BALANCES_PATH)))
        self.assertEqual(Decimal(1000), self.connector.get_balance("USD"))

    async def test_nobody_is_asked_for_the_time(self):
        await self.connector._update_time_synchronizer()
        await self.connector._update_time_synchronizer(pass_on_non_cancelled_error=True)
        self.assertEqual([], self.stand_in.requests)

    async def test_a_refused_request_is_never_sent_a_second_time(self):
        self.assertFalse(self.connector._is_request_exception_related_to_time_synchronizer(IOError("timestamp expired")))
        self.stand_in.refuse_next(PlainDialect.BALANCES_PATH, 401, "TIMESTAMP_EXPIRED")
        with self.assertRaises(PolledRefusalError) as refusal:
            await self.connector._api_get(path_url=PlainDialect.BALANCES_PATH, is_auth_required=True)
        self.assertEqual(401, refusal.exception.status)
        self.assertEqual(1, len(self.stand_in.requests))


class TestPlacingStarts(PlainExchangeTestCase):
    async def test_buy_and_sell_pass_everything_on(self):
        for name, trade_type in (("buy", TradeType.BUY), ("sell", TradeType.SELL)):
            with self.subTest(name):
                create = self.patch(self.connector, "_create_order", AsyncMock())
                at_call = self.connector._stops, self.connector._balance_failures
                order_id = getattr(self.connector, name)(
                    self.PAIR, Decimal("1.5"), OrderType.LIMIT, Decimal(99), extra="kept")
                await self.connector.stop_network()
                await self.until(lambda: create.await_count)
                create.assert_awaited_once_with(
                    trade_type=trade_type, order_id=order_id, trading_pair=self.PAIR, amount=Decimal("1.5"),
                    order_type=OrderType.LIMIT, price=Decimal(99), extra="kept", _at_order_start=at_call)

    async def test_the_client_order_id_is_a_new_uuid_without_a_prefix(self):
        self.patch(self.connector, "_create_order", AsyncMock())
        ids = [self.connector.buy(self.PAIR, Decimal(1), price=Decimal(99)) for _ in range(50)]
        self.assertEqual(50, len(set(ids)))
        for order_id in ids:
            self.assertRegex(order_id, r"\A[0-9a-f]{32}\Z")
        self.assertEqual("", self.connector.client_order_id_prefix)

    async def test_an_exchange_can_make_its_own_ids(self):
        self.patch(self.connector, "_create_order", AsyncMock())
        self.patch(self.connector, "_new_client_order_id", side_effect=["first", "second"])
        self.assertEqual("first", self.connector.buy(self.PAIR, Decimal(1), price=Decimal(99)))
        self.assertEqual("second", self.connector.sell(self.PAIR, Decimal(1), price=Decimal(99)))


class TestLastTradedPrice(PlainExchangeTestCase):
    async def test_a_fresh_quote_answers_without_a_request(self):
        await self.connector._update_quotes([self.PAIR, self.OTHER_PAIR])
        asked = len(self.stand_in.requests)
        self.assertEqual(
            {self.PAIR: 100.5, self.OTHER_PAIR: 5.25},  # the middle of bid and ask, and the last price
            await self.connector.get_last_traded_prices([self.PAIR, self.OTHER_PAIR]))
        self.assertEqual(asked, len(self.stand_in.requests))

    async def test_an_old_quote_is_asked_for_once_and_only_for_that_pair(self):
        self.patch(CONSTANTS, "PRICE_MAX_AGE", 1.0)
        await self.connector._update_quotes([self.PAIR, self.OTHER_PAIR])
        self.stand_in.set_quote(self.PAIR, 200, 202)
        await asyncio.sleep(1.1)
        asked = len(self.stand_in.requests)
        self.assertEqual(201.0, await self.connector._get_last_traded_price(self.PAIR))
        self.assertEqual([{"pairs": self.PAIR}], [request.parameters for request in self.stand_in.requests[asked:]])

    async def test_a_pair_that_nobody_polls_has_a_price_too(self):
        self.connector = self.new_connector([self.PAIR])
        self.assertEqual(5.25, await self.connector._get_last_traded_price(self.OTHER_PAIR))
        self.assertEqual({"pairs": self.OTHER_PAIR}, self.stand_in.requests[-1].parameters)

    async def test_a_price_that_is_not_known_is_neither_zero_nor_the_old_one(self):
        self.patch(CONSTANTS, "PRICE_MAX_AGE", 1.0)
        await self.connector._update_quotes([self.PAIR])
        self.assertEqual(100.5, await self.connector._get_last_traded_price(self.PAIR))
        del self.stand_in.quotes[self.PAIR]
        await asyncio.sleep(1.1)
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.connector._get_last_traded_price(self.PAIR)


class TestWhatTheBaseSays(PlainExchangeTestCase):
    async def test_no_log_line_has_a_query_a_header_or_the_body_of_an_answer(self):
        self.patch(PlainPolledExchange, "QUOTE_POLL_INTERVAL", 0.05)
        for path in (PlainDialect.PAIRS_PATH, PlainDialect.QUOTES_PATH, PlainDialect.BALANCES_PATH):
            self.stand_in.refuse_next(path, 500, "INTERNAL")
        with self.assertLogs(level=1) as logs:
            await self.connector.start_network()
            for _ in range(3):
                await self.one_status_pass()
            await self.until(lambda: self.connector.ready and not self.stand_in._faults)
        text = "\n".join(logs.output)
        self.assertIn("Failed to update balances. Error: HTTP 500", text)
        for secret in self.stand_in.secrets():
            self.assertNotIn(secret, text)

    async def test_the_error_of_a_request_says_what_happened_and_nothing_else(self):
        async def error_of(**kwargs):
            with self.assertRaises(Exception) as caught:
                await asyncio.wait_for(self.connector._api_get(
                    path_url=PlainDialect.ORDER_PATH, params={"client_order_id": "a-query"}, is_auth_required=True,
                    **kwargs), timeout=5)
            for secret in (*self.stand_in.secrets(), "a-query"):
                self.assertNotIn(secret, str(caught.exception))
            self.assertTrue(caught.exception.__suppress_context__)
            return caught.exception

        self.stand_in.refuse_next(PlainDialect.ORDER_PATH, 503, "BUSY")
        refusal = await error_of()
        self.assertIsInstance(refusal, PolledRefusalError)
        self.assertEqual(503, refusal.status)
        for _ in range(2):  # aiohttp itself asks a second time
            self.stand_in.drop_next_request(PlainDialect.ORDER_PATH, is_closed=True)
        self.assertIsInstance(await error_of(), ConnectionError)

    async def test_the_defaults_are_the_ones_of_the_specification(self):
        self.assertEqual(
            (10.0, 5.0, False, False, False),
            (PolledExchangeBase.ORDER_POLL_INTERVAL, PolledExchangeBase.QUOTE_POLL_INTERVAL,
             PolledExchangeBase.ORDER_BOOK_IS_BEST_PRICES_ONLY, PolledExchangeBase.MARKET_DATA_NEEDS_KEYS,
             PolledExchangeBase.CAN_CANCEL_BY_CLIENT_ORDER_ID))
        names = {name: value for name, value in vars(CONSTANTS).items() if name.isupper()}
        self.assertEqual({
            "UNKNOWN_EXCHANGE_ORDER_ID": "UNKNOWN", "PLACE_ORDER_TIMEOUT": 15.0, "CANCEL_REQUEST_TIMEOUT": 15.0,
            "QUOTE_REQUEST_TIMEOUT": 5.0, "QUOTE_POLL_INTERVAL": 5.0, "PRICE_MAX_AGE": 15.0,
            "ORDER_POLL_INTERVAL": 10.0, "BALANCE_POLL_INTERVAL": 30.0, "RULES_POLL_INTERVAL": 1800.0,
            "MISSING_ORDER_WARNING_INTERVAL": 300.0, "MISSING_ORDER_MIN_MISSES": 3, "MISSING_ORDER_MIN_SECONDS": 300.0,
            "MISSING_ORDER_CHECK_INTERVAL": 150.0, "MIN_AMOUNT_STEP": Decimal("0.00000001"),
            "BEST_PRICES_LEVEL_AMOUNT": Decimal(1), "NO_CLIENT_ID_MARKER": "no-client-id:"}, names)

    async def test_the_six_errors_exist(self):
        errors = {
            name for name, value in vars(polled_errors).items() if isinstance(value, type) and issubclass(value, Exception)}
        self.assertEqual({
            "OrderNotSentError", "PolledAuthError", "PolledAnswerIncompleteError", "PolledDepthNotAvailableError",
            "PolledRefusalError", "PolledOrderMissingError"}, errors)
        refusal = PolledRefusalError(429, "TOO_MANY", "Too many requests.")
        self.assertEqual((429, "TOO_MANY", "Too many requests."), (refusal.status, refusal.code, refusal.message))
        self.assertEqual("HTTP 429, code TOO_MANY: Too many requests.", str(refusal))

    async def test_each_exchange_says_itself_what_not_found_means(self):
        self.assertIn("_is_order_not_found_during_status_update_error", PolledExchangeBase.__abstractmethods__)
