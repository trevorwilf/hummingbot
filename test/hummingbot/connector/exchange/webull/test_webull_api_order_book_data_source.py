"""The prices of Webull: how they are asked for, when they are too old, and what the order books do not answer."""

import asyncio
import math
import time
from decimal import Decimal
from test.hummingbot.connector.exchange.webull.test_webull_rules_and_balances import (
    BUDGETS,
    INSTRUMENTS,
    SNAPSHOTS,
    WebullConnectorTestCase,
)
from unittest.mock import PropertyMock, patch

from hummingbot.connector.exchange.webull import webull_constants as CONSTANTS
from hummingbot.connector.exchange.webull.webull_api_order_book_data_source import (
    WebullAPIOrderBookDataSource,
    WebullOrderBook,
)
from hummingbot.connector.exchange.webull.webull_exchange import WebullExchange
from hummingbot.connector.utilities.polled_exchange import polled_constants
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledDepthNotAvailableError,
    PolledRefusalError,
)
from hummingbot.connector.utilities.polled_exchange.polled_order_book_data_source import PolledQuote
from hummingbot.core.api_throttler.data_types import RateLimit


class TestAskingForPrices(WebullConnectorTestCase):
    FASTER = 2.5  # than the real times, see shorten_the_times

    def symbols_asked_for(self) -> list:
        return [request.parameters["symbols"].split(",") for request in self.stand_in.requests_for(SNAPSHOTS)]

    async def assert_one_snapshot_for_mid_prices(self, count):
        pairs = self.list_coins(count)
        self.patch(CONSTANTS, "RATE_LIMITS", BUDGETS)
        self.patch(WebullExchange, "QUOTE_POLL_INTERVAL", polled_constants.QUOTE_POLL_INTERVAL)
        self.connector = self.new_connector(pairs, trading_required=False)
        budget, _ = self.connector._throttler.get_related_limits(SNAPSHOTS)
        self.assertEqual((1, 2), (budget.limit, budget.time_interval))
        await self.connector._update_trading_rules()
        prices = await self.connector.get_fresh_mid_prices(pairs)
        self.assertEqual([[pair.replace("-", "") for pair in pairs]], self.symbols_asked_for())
        self.assertEqual(
            {pair: Decimal(bid) + Decimal("0.5") for bid, pair in enumerate(pairs, start=1)},
            {pair: mid for pair, (mid, age) in prices.items()})

    async def test_mid_prices_of_six_pairs_with_the_real_budget(self):
        await self.assert_one_snapshot_for_mid_prices(6)

    async def test_mid_prices_of_twenty_pairs_with_the_real_budget(self):
        await self.assert_one_snapshot_for_mid_prices(20)

    async def test_mid_prices_ask_again_only_for_the_pair_whose_quote_time_has_expired(self):
        pairs = [self.PAIR, self.OTHER_PAIR]
        self.stand_in.set_quote(self.PAIR, 70, 71, age_seconds=50)
        first = await self.connector.get_fresh_mid_prices(pairs)
        self.assertEqual(Decimal("70.5"), first[self.PAIR][0])
        self.patch(CONSTANTS, "WEBULL_QUOTE_MAX_AGE", 40.0)
        self.patch(WebullExchange, "QUOTE_POLL_INTERVAL", -1.0)
        self.stand_in.set_quote(self.PAIR, 80, 81)
        self.stand_in.set_quote(self.OTHER_PAIR, 10, 11)
        prices = await self.connector.get_fresh_mid_prices(pairs)
        self.assertEqual([["BTCUSD", "ETHUSD"], ["BTCUSD"]], self.symbols_asked_for())
        self.assertEqual((Decimal("80.5"), Decimal("5.5")), (prices[self.PAIR][0], prices[self.OTHER_PAIR][0]))

    def shorten_the_times(self):
        """
        For the next connector. The real budget gives one request every 2 seconds, and an answer may take 5. Here it is one
        every 0.8 seconds, and an answer may take 2.
        """
        real = next(budget for budget in BUDGETS if budget.limit_id == SNAPSHOTS)
        self.assertEqual((1, 2, 5.0), (real.limit, real.time_interval, polled_constants.QUOTE_REQUEST_TIMEOUT))
        short = RateLimit(limit_id=SNAPSHOTS, limit=1, time_interval=real.time_interval / self.FASTER)
        self.patch(CONSTANTS, "RATE_LIMITS", [
            short if budget.limit_id == SNAPSHOTS else budget for budget in CONSTANTS.RATE_LIMITS])
        self.patch(polled_constants, "QUOTE_REQUEST_TIMEOUT", 5.0 / self.FASTER)

    async def test_the_book_has_the_best_prices_with_their_sizes(self):
        await self.start_until_ready()
        book = self.connector.get_order_book(self.PAIR)
        self.assertIsInstance(book, WebullOrderBook)
        self.assertEqual([(70, 3.5)], [(row.price, row.amount) for row in book.bid_entries()])
        self.assertEqual([(71, 4.25)], [(row.price, row.amount) for row in book.ask_entries()])
        self.assertEqual(70.25, book.last_trade_price)

    async def test_a_poll_is_one_request_for_all_pairs_at_most(self):
        """
        Each poll puts one snapshot for each pair, whatever was requested. One that comes a moment before the quotes are older
        than the time between two polls asks for nothing. The clock of Windows is so coarse that this happens. Then the next
        one asks.
        """
        self.patch(WebullExchange, "QUOTE_POLL_INTERVAL", 0.5)  # after each poll there is time to look
        # A check right between an answer and its poll would put the same quotes once more.
        self.patch(WebullAPIOrderBookDataSource, "AGE_CHECK_INTERVAL", 60)
        source, output = self.connector.order_book_tracker.data_source, asyncio.Queue()
        listener = asyncio.ensure_future(source.listen_for_order_book_snapshots(asyncio.get_running_loop(), output))
        asked = [0]  # before the first poll, and after each one
        try:
            while asked[-1] < 3:
                messages = [await asyncio.wait_for(output.get(), timeout=20) for _ in range(2)]
                self.assertEqual([self.PAIR, self.OTHER_PAIR], [message.trading_pair for message in messages])
                asked.append(self.number_of_requests(SNAPSHOTS))
                self.assertIn(asked[-1] - asked[-2], (0, 1), asked)
                self.assertLess(0, asked[-1] - asked[max(0, len(asked) - 3)], asked)  # never two in a row without one
            sent = [request.parameters for request in self.stand_in.requests_for(SNAPSHOTS)]
        finally:
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)
        self.assertEqual([{"symbols": "BTCUSD,ETHUSD", "category": "US_CRYPTO"}] * 3, sent)

    async def test_one_request_is_for_20_symbols_at_most(self):
        pairs = self.list_coins(45)
        await self.connector._update_quotes(pairs)
        self.assertEqual([20, 20, 5], [len(symbols) for symbols in self.symbols_asked_for()])
        self.assertEqual(
            {trading_pair: Decimal(bid) for bid, trading_pair in enumerate(pairs, start=1)},
            {trading_pair: quote.book.bids[0][0] for trading_pair, quote in self.connector._last_quotes.items()})

    async def test_a_poll_for_70_pairs_has_the_time_that_its_requests_need(self):
        """The four requests of this poll need longer than one of them may take."""
        pairs = self.list_coins(70)
        self.shorten_the_times()
        self.connector = self.new_connector(pairs)
        await self.connector.start_network()
        await self.until(lambda: len(self.connector._last_quotes) == 70, seconds=15)
        for bid, trading_pair in enumerate(pairs, start=1):
            self.assertEqual(bid + 1, self.ask_price(trading_pair))
        self.assertEqual([20, 20, 20, 10], [len(symbols) for symbols in self.symbols_asked_for()[:4]])
        # Each quote has the age of its own request.
        self.assertEqual(4, len({quote.request for quote in self.connector._last_quotes.values()}))

    async def test_the_polls_for_100_pairs_renew_all_prices_within_the_budget(self):
        """Each poll needs five requests, which take longer than the time between two polls. The next one begins at once."""
        pairs = self.list_coins(100)
        self.shorten_the_times()
        self.patch(WebullExchange, "QUOTE_POLL_INTERVAL", polled_constants.QUOTE_POLL_INTERVAL / self.FASTER)
        self.connector = self.new_connector(pairs)
        await self.connector.start_network()
        # With the first request of the third poll the second one is over.
        await self.until(lambda: self.number_of_requests(SNAPSHOTS) >= 11, seconds=60)
        symbols = [trading_pair.replace("-", "") for trading_pair in pairs]
        one_poll = [symbols[start:start + 20] for start in range(0, 100, 20)]
        self.assertEqual([*one_poll, *one_poll, one_poll[0]], self.symbols_asked_for()[:11])
        # Webull takes one of them in a second.
        moments = [moment for request, moment in zip(self.stand_in.requests, self.stand_in.moments)
                   if request.path == SNAPSHOTS]
        self.assertLess(1 / self.FASTER, min(later - earlier for earlier, later in zip(moments, moments[1:])))
        quotes = self.connector._last_quotes
        self.assertEqual(set(pairs), set(quotes))
        self.assertLess(5, min(quote.request for quote in quotes.values()))  # none of them is from the first poll
        for bid, trading_pair in enumerate(pairs, start=1):
            self.assertEqual(bid + 1, self.ask_price(trading_pair))

    async def test_who_asks_for_one_pair_each_at_the_same_time_gets_one_request_each(self):
        """All five together need longer than one of them may take. So the time of each one counts from its own turn on."""
        pairs = self.list_coins(5)
        for last, trading_pair in enumerate(pairs, start=1):
            self.stand_in.set_quote(trading_pair, last, last + 1, last=last)
        self.shorten_the_times()
        self.connector = self.new_connector(pairs)
        await self.connector._update_trading_rules()
        source = self.connector.order_book_tracker.data_source
        books, prices = await asyncio.gather(
            asyncio.gather(*(source.get_new_order_book(trading_pair) for trading_pair in pairs[:2])),
            asyncio.gather(*(self.connector._get_last_traded_price(trading_pair) for trading_pair in pairs[2:])))
        self.assertEqual([1, 2, 3, 4, 5], [book.last_trade_price for book in books] + prices)
        self.assertEqual([[f"C{number}USD"] for number in range(1, 6)], self.symbols_asked_for())

    async def test_who_gets_its_turn_asks_only_for_what_the_others_have_not_brought(self):
        """The first one of these three brings a part of what the second one needs, and all for the last one."""
        self.patch(WebullExchange, "QUOTE_POLL_INTERVAL", 60)
        pairs = self.list_coins(5)
        await asyncio.gather(*(
            self.connector._update_quotes(asked_for) for asked_for in (pairs[:3], pairs[1:], pairs[:2])))
        self.assertEqual([["C1USD", "C2USD", "C3USD"], ["C4USD", "C5USD"]], self.symbols_asked_for())
        self.assertEqual(pairs, list(self.connector._last_quotes))

    async def test_only_a_quote_that_is_older_than_the_time_between_two_polls_is_asked_for_again(self):
        self.assertEqual(5.0, polled_constants.QUOTE_POLL_INTERVAL)
        self.patch(WebullExchange, "QUOTE_POLL_INTERVAL", polled_constants.QUOTE_POLL_INTERVAL)
        await self.connector._update_quotes([self.PAIR])
        for age, number_of_requests in ((4.95, 1), (5.0, 1), (5.01, 2)):
            with self.subTest(age=age), patch.object(PolledQuote, "age", PropertyMock(return_value=age)):
                await self.connector._update_quotes([self.PAIR])
                self.assertEqual(number_of_requests, self.number_of_requests(SNAPSHOTS))

    async def test_a_stop_ends_the_calls_that_wait_for_their_turn(self):
        """The first one needs a second request after the one that is under way. The other one waits for its only one."""
        pairs = self.list_coins(21)
        await self.connector._update_trading_rules()
        has_come, may_go_on = self.hold_back(SNAPSHOTS, is_first_only=True)
        asking = [
            asyncio.ensure_future(self.connector._update_quotes(asked_for)) for asked_for in (pairs, pairs[20:])]
        await asyncio.wait_for(has_come.wait(), timeout=20)
        await self.connector.stop_network()
        may_go_on.set()
        results = await asyncio.wait_for(asyncio.gather(*asking, return_exceptions=True), timeout=20)
        self.assertEqual([ConnectionError] * 2, [type(result) for result in results])
        self.assertEqual({}, self.connector._last_quotes)
        self.assertEqual(1, self.number_of_requests(SNAPSHOTS))
        await self.connector._update_quotes(pairs)  # the next one who asks is not concerned
        self.assertEqual(pairs, list(self.connector._last_quotes))

    async def test_prices_that_waited_for_the_symbols_during_a_stop_do_not_count(self):
        """
        Somebody else has asked for the symbols, and the stop comes before they are there. The read has begun before it. So
        nothing more is asked for, also if it is another one who waits for the symbols alone.
        """
        has_come, may_go_on = self.hold_back(INSTRUMENTS)
        listing = asyncio.ensure_future(self.connector.all_trading_pairs())
        await asyncio.wait_for(has_come.wait(), timeout=20)
        waiting = [
            asyncio.ensure_future(ask) for ask in (
                self.connector._update_quotes([self.PAIR]), self.connector.all_trading_pairs())]
        await asyncio.sleep(0.05)  # from now on they wait for them too
        await self.connector.stop_network()
        known = self.what_is_known()
        may_go_on.set()
        self.assertEqual([], await asyncio.wait_for(listing, timeout=20))
        results = await asyncio.wait_for(asyncio.gather(*waiting, return_exceptions=True), timeout=20)
        self.assertEqual([ConnectionError] * 2, [type(result) for result in results])
        await asyncio.sleep(0.1)  # long enough for another request
        self.assertEqual([INSTRUMENTS], [request.path for request in self.stand_in.requests])
        self.assertEqual(known, self.what_is_known())
        self.assertEqual({}, self.connector._last_quotes)
        await self.connector._update_quotes([self.PAIR])  # the next one who asks is not concerned
        self.assertEqual([self.PAIR], list(self.connector._last_quotes))

    async def test_who_gives_up_does_not_take_the_price_of_another_one_away(self):
        """
        The first one of the two gives up while its request is under way, or while both wait for the one of somebody else.
        That one gives up right after it then, as nothing answers it.
        """
        self.patch(polled_constants, "QUOTE_REQUEST_TIMEOUT", 60.0)  # so nothing here ends by it
        pairs = self.list_coins(3)
        for last, trading_pair in enumerate(pairs, start=1):
            self.stand_in.set_quote(trading_pair, last, last + 1, last=last)
        self.connector = self.new_connector(pairs)
        await self.connector._update_trading_rules()
        for is_sent in (False, True):
            with self.subTest(is_sent=is_sent):
                self.connector._last_quotes.clear()
                asked = self.number_of_requests(SNAPSHOTS)
                self.stand_in.lose_next_answer(SNAPSHOTS)
                *somebody, first, second = (
                    asyncio.ensure_future(self.connector._get_last_traded_price(trading_pair))
                    for trading_pair in (pairs[:2] if is_sent else [pairs[2], *pairs[:2]]))
                await self.until(lambda: self.number_of_requests(SNAPSHOTS) == asked + 1)
                for lookup in (first, *somebody):
                    lookup.cancel()
                self.assertEqual(2, await asyncio.wait_for(second, timeout=20))
                self.assertEqual([True] * (2 - is_sent), [lookup.cancelled() for lookup in (first, *somebody)])
                self.assertEqual([["C1USD"] if is_sent else ["C3USD"], ["C2USD"]], self.symbols_asked_for()[asked:])

    async def test_who_waits_has_the_price_as_soon_as_another_one_has_brought_it(self):
        """
        Three ask at the same time. The first answer has all that the last one needs, and nothing answers the request of the
        second one. By its quote_time the price is good for a few seconds more, so there is no time to wait for that.
        """
        self.patch(WebullExchange, "QUOTE_POLL_INTERVAL", 60)
        self.patch(polled_constants, "QUOTE_REQUEST_TIMEOUT", 60.0)  # so nothing here ends by it
        self.stand_in.set_quote(self.PAIR, 70, 71, last="70.25", age_seconds=55)
        await self.connector._update_trading_rules()
        self.stand_in.change_next_answer(SNAPSHOTS)  # the first one is as it has to be
        self.stand_in.lose_next_answer(SNAPSHOTS)
        first, second, third = (
            asyncio.ensure_future(self.connector._get_last_traded_price(trading_pair))
            for trading_pair in (self.PAIR, self.OTHER_PAIR, self.PAIR))
        self.assertEqual([70.25, 70.25], await asyncio.wait_for(asyncio.gather(first, third), timeout=10))
        await self.until(lambda: self.number_of_requests(SNAPSHOTS) == 2)
        self.assertFalse(second.done())
        self.assertEqual([["BTCUSD"], ["ETHUSD"]], self.symbols_asked_for())
        second.cancel()
        await asyncio.gather(second, return_exceptions=True)

    async def test_who_waits_has_its_turn_before_the_next_request_of_a_larger_call(self):
        pairs = self.list_coins(62)
        await self.connector._update_trading_rules()
        has_come, may_go_on = self.hold_back(SNAPSHOTS, is_first_only=True)
        asking = [asyncio.ensure_future(self.connector._update_quotes(pairs[:60]))]
        await asyncio.wait_for(has_come.wait(), timeout=20)
        asking += [asyncio.ensure_future(self.connector._update_quotes([trading_pair])) for trading_pair in pairs[60:]]
        await asyncio.sleep(0.05)  # from now on they wait for their turn
        may_go_on.set()
        await asyncio.wait_for(asyncio.gather(*asking), timeout=20)
        self.assertEqual([20, 1, 1, 20, 20], [len(symbols) for symbols in self.symbols_asked_for()])
        self.assertEqual(set(pairs), set(self.connector._last_quotes))

    async def test_a_request_that_nobody_waits_for_any_more_is_never_sent(self):
        """Three requests are needed. Whoever has asked gives up while the first one is under way."""
        pairs = self.list_coins(45)
        await self.connector._update_trading_rules()
        self.stand_in.lose_next_answer(SNAPSHOTS)
        lookup = asyncio.ensure_future(self.connector.get_last_traded_prices(pairs))
        await self.until(lambda: self.number_of_requests(SNAPSHOTS) == 1)
        lookup.cancel()
        await asyncio.gather(lookup, return_exceptions=True)
        self.assertTrue(lookup.cancelled())
        await asyncio.sleep(0.2)  # long enough for another request
        self.assertEqual(1, self.number_of_requests(SNAPSHOTS))
        # Nothing of it stands in the way of the next one who asks.
        await asyncio.wait_for(self.connector._update_quotes(pairs[:4]), timeout=20)
        self.assertEqual([["C1USD", "C2USD", "C3USD", "C4USD"]], self.symbols_asked_for()[1:])
        self.assertEqual(pairs[:4], list(self.connector._last_quotes))

    async def test_who_has_a_price_does_not_wait_for_the_request_of_another_one(self):
        """The two ask at the same time, and nothing answers the request of the second one."""
        self.patch(polled_constants, "QUOTE_REQUEST_TIMEOUT", 60.0)  # so nothing here ends by it
        await self.connector._update_trading_rules()
        self.stand_in.change_next_answer(SNAPSHOTS)  # the first one of the two is as it has to be
        self.stand_in.lose_next_answer(SNAPSHOTS)
        first, second = (
            asyncio.ensure_future(self.connector._get_last_traded_price(trading_pair))
            for trading_pair in (self.PAIR, self.OTHER_PAIR))
        self.assertEqual(70.25, await asyncio.wait_for(first, timeout=10))
        await self.until(lambda: self.number_of_requests(SNAPSHOTS) == 2)
        # Neither does the next one who asks for that price.
        self.assertEqual(70.25, await asyncio.wait_for(self.connector._get_last_traded_price(self.PAIR), timeout=10))
        self.assertFalse(second.done())
        self.assertEqual([["BTCUSD"], ["ETHUSD"]], self.symbols_asked_for())
        second.cancel()
        await asyncio.gather(second, return_exceptions=True)

    async def test_refused_credentials_give_no_price_and_stop_the_remaining_requests_of_the_call(self):
        """The HTTP status is enough, also if the text of the answer never comes."""
        self.patch(polled_constants, "QUOTE_REQUEST_TIMEOUT", 60.0)  # so nothing here ends by it
        pairs = self.list_coins(41)
        await self.connector._update_trading_rules()
        for good_requests, has_body in ((0, True), (1, True), (0, False), (1, False)):
            with self.subTest(good_requests=good_requests, has_body=has_body):
                self.connector._last_quotes.clear()
                asked = self.number_of_requests(SNAPSHOTS)
                for _ in range(good_requests):
                    self.stand_in.change_next_answer(SNAPSHOTS)  # it is as it has to be
                self.stand_in.refuse_next(SNAPSHOTS, 401, "INVALID_TOKEN", has_body=has_body)
                with self.assertRaises(PolledAuthError):
                    await asyncio.wait_for(self.connector._update_quotes(pairs), timeout=20)
                self.assertEqual(asked + good_requests + 1, self.number_of_requests(SNAPSHOTS))
                self.assertEqual(pairs[:20 * good_requests], list(self.connector._last_quotes))
                await self.connector._update_quotes(pairs)  # the next one who asks is not concerned
                self.assertEqual(41, len(self.connector._last_quotes))

    async def test_after_credentials_refused_for_the_symbols_no_price_is_asked_for(self):
        """Nobody has read the trading rules here. So the first of the two requests for prices needs the symbols before."""
        pairs = self.list_coins(21)
        for has_body in (True, False):
            with self.subTest(has_body=has_body):
                self.connector, asked = self.new_connector(pairs), self.number_of_requests(INSTRUMENTS)
                for ask in (lambda: self.connector._update_quotes(pairs), self.connector.all_trading_pairs):
                    self.stand_in.refuse_next(INSTRUMENTS, 401, "INVALID_TOKEN", has_body=has_body)
                    with self.assertRaises(PolledAuthError):
                        await asyncio.wait_for(ask(), timeout=20)
                self.assertEqual(asked + 2, self.number_of_requests(INSTRUMENTS))
                self.assertEqual({}, self.connector._last_quotes)
                await self.connector._update_quotes(pairs)  # the next one who asks is not concerned
                self.assertEqual(21, len(self.connector._last_quotes))
        self.assertEqual([20, 1] * 2, [len(symbols) for symbols in self.symbols_asked_for()])

    async def test_another_error_of_the_symbols_is_logged_and_there_are_none(self):
        """That is what the base class does."""
        self.stand_in.refuse_next(INSTRUMENTS, 500, "SYSTEM_ERROR")
        with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
            self.assertEqual([], await self.connector.all_trading_pairs())
        self.assertIn("There was an error requesting exchange info.", logs.output[0])
        self.assertEqual([self.PAIR, self.OTHER_PAIR], await self.connector.all_trading_pairs())

    async def test_a_new_book_never_leads_to_a_second_request(self):
        """
        It asks because of the quote_time. While it waits the quote gets too old by its own age as well. Then the network
        stops, or the request takes too long. The base class would ask once more for a quote like that.
        """
        self.patch(WebullExchange, "QUOTE_POLL_INTERVAL", -1.0)  # no quote is too new to be asked for again
        for has_stopped in (True, False):
            with self.subTest(has_stopped=has_stopped):
                self.connector = self.new_connector([self.PAIR])  # nobody starts it, so nothing polls
                self.stand_in.set_quote(self.PAIR, 70, 71, age_seconds=50)
                await self.connector._update_quotes([self.PAIR])
                quote, asked = self.connector._last_good_quote(self.PAIR), self.number_of_requests(SNAPSHOTS)
                self.stand_in.set_quote(self.PAIR, 80, 81)  # a second request would bring a price that is good
                has_come, may_go_on = self.hold_back(SNAPSHOTS, is_first_only=True)
                with patch.object(CONSTANTS, "WEBULL_QUOTE_MAX_AGE", 40.0), \
                        patch.object(polled_constants, "PRICE_MAX_AGE", 1.0), \
                        patch.object(polled_constants, "QUOTE_REQUEST_TIMEOUT", 60.0 if has_stopped else 1.5):
                    source = self.connector.order_book_tracker.data_source
                    making = asyncio.ensure_future(source.get_new_order_book(self.PAIR))
                    await asyncio.wait_for(has_come.wait(), timeout=20)
                    self.assertFalse(quote.is_old)
                    await self.until(lambda: quote.is_old)
                    if has_stopped:
                        await self.connector.stop_network()
                        may_go_on.set()
                    book = await asyncio.wait_for(making, timeout=20)
                    await asyncio.sleep(0.2)  # long enough for another request
                    self.assertEqual(([], []), (list(book.bid_entries()), list(book.ask_entries())))
                self.assertEqual(asked + 1, self.number_of_requests(SNAPSHOTS))

    async def test_a_start_drops_the_prices_that_were_asked_for_before_it(self):
        """Each start begins with a stop, also the first one. Its own poll brings the prices of now."""
        self.patch(WebullExchange, "QUOTE_POLL_INTERVAL", 60)  # so there is one poll after each start
        await self.connector._update_trading_rules()
        for is_running in (False, True):
            with self.subTest(is_running=is_running):
                self.stand_in.set_quote(self.PAIR, 70, 71)
                self.connector._last_quotes.clear()
                has_come, may_go_on = self.hold_back(SNAPSHOTS, is_first_only=True)
                lookup = asyncio.ensure_future(self.connector._get_last_traded_price(self.PAIR))
                await asyncio.wait_for(has_come.wait(), timeout=20)
                self.stand_in.set_quote(self.PAIR, 80, 81)
                await self.connector.start_network()
                may_go_on.set()
                with self.assertRaises(ConnectionError):
                    await asyncio.wait_for(lookup, timeout=20)
                await self.until(lambda: (
                    self.connector.order_book_tracker.ready and self.ask_price() == 81
                    and self.ask_price(self.OTHER_PAIR) == 6))

    async def test_an_error_reaches_only_the_one_whose_request_has_it(self):
        self.stand_in.refuse_next(SNAPSHOTS, 500, "SYSTEM_ERROR")
        results = await asyncio.gather(
            *(self.connector._update_quotes([trading_pair]) for trading_pair in (self.PAIR, self.OTHER_PAIR)),
            return_exceptions=True)
        self.assertEqual([PolledRefusalError, type(None)], [type(result) for result in results])
        self.assertEqual([self.OTHER_PAIR], list(self.connector._last_quotes))
        self.assertEqual([["BTCUSD"], ["ETHUSD"]], self.symbols_asked_for())

    async def test_an_error_of_one_request_leaves_the_prices_of_the_others(self):
        pairs = self.list_coins(45)
        self.stand_in.change_next_answer(SNAPSHOTS)  # the first one of the three is as it has to be
        self.stand_in.refuse_next(SNAPSHOTS, 500, "SYSTEM_ERROR")
        with self.assertRaises(PolledRefusalError):
            await self.connector._update_quotes(pairs)
        self.assertEqual(pairs[:20] + pairs[40:], list(self.connector._last_quotes))
        # Credentials that are refused are the same for all: nothing more is asked.
        asked = self.number_of_requests(SNAPSHOTS)
        self.stand_in.refuse_next(SNAPSHOTS, 401, "INVALID_TOKEN")
        with self.assertRaises(PolledAuthError):
            await self.connector._update_quotes(pairs)
        self.assertEqual(asked + 1, self.number_of_requests(SNAPSHOTS))

    async def test_a_pair_that_webull_does_not_list_is_not_asked_for(self):
        books = await self.connector._request_quotes([self.PAIR, "NONE-USD"])
        self.assertEqual([self.PAIR], list(books))
        self.assertEqual({}, await self.connector._request_quotes(["NONE-USD"]))
        self.assertEqual([["BTCUSD"]], self.symbols_asked_for())

    async def test_a_start_lists_the_instruments_once_and_then_asks_for_prices(self):
        await self.start_until_ready()
        self.assertEqual(1, self.number_of_requests(INSTRUMENTS))
        paths = [request.path for request in self.stand_in.requests]
        self.assertLess(paths.index(INSTRUMENTS), paths.index(SNAPSHOTS))

    async def test_the_tracker_alone_gets_prices_too(self):
        """Paper trading starts nothing else of the connector, so nobody reads the trading rules."""
        tracker = self.connector.order_book_tracker
        tracker.start()
        await self.until(lambda: tracker.ready and not tracker.order_books[self.PAIR].snapshot[1].empty)
        self.assertEqual(71, tracker.order_books[self.PAIR].get_price(True))
        self.assertEqual({}, self.connector.trading_rules)

    async def test_refused_credentials_are_logged_once_with_both_causes(self):
        for _ in range(3):
            self.stand_in.refuse_next(SNAPSHOTS, 401, "INVALID_TOKEN")
        source = self.connector.order_book_tracker.data_source
        self.assertIsInstance(source, WebullAPIOrderBookDataSource)
        with self.assertLogs(source.logger(), level="WARNING") as logs:
            await self.connector.start_network()
            await self.pass_until_ready()
            await self.until(lambda: self.ask_price() == 71 and self.ask_price(self.OTHER_PAIR) == 6)
        lines = [line for line in logs.output if "could not be read" in line]
        self.assertEqual(1, len(lines), logs.output)
        self.assertIn("The token", lines[0])
        self.assertIn("The signature", lines[0])


class TestWhichPricesCount(WebullConnectorTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.connector._update_trading_rules()

    async def quote_after(self, **change):
        """What is known of the pair after one request whose answer has this change."""
        self.connector._last_quotes.clear()
        self.stand_in.change_next_answer(SNAPSHOTS, **change)
        await self.connector._update_quotes([self.PAIR])
        return self.connector._last_good_quote(self.PAIR)

    async def test_prices_that_cannot_be_read_are_none(self):
        for change in (
            {"bid": None}, {"bid": "0"}, {"bid": 70.0}, {"bid": "72"}, {"ask": "much"}, {"ask": "NaN"}, {"ask": True},
            {"bid_size": "0"}, {"bid_size": None}, {"ask_size": ""}, {"quote_time": None}, {"quote_time": "now"},
            {"quote_time": "0"}, {"quote_time": "1E400"}, {"symbol": "ETHUSD"}, {"symbol": None}, {"symbol": ["BTCUSD"]},
        ):
            with self.subTest(change=change):
                self.assertIsNone(await self.quote_after(**change))
        self.assertIsNotNone(await self.quote_after())
        self.assertIsNotNone(await self.quote_after(quote_time=int(time.time() * 1000)))  # a number is as good as a text

    async def test_a_row_that_cannot_be_read_does_not_take_the_other_prices_away(self):
        snapshot = self.dialect.snapshot

        def snapshot_with_a_fault(symbol, quote):
            return {**snapshot(symbol, quote), **({"bid": None} if symbol == "BTCUSD" else {})}

        self.patch(self.dialect, "snapshot", snapshot_with_a_fault)
        await self.connector._update_quotes([self.PAIR, self.OTHER_PAIR])
        self.assertEqual([self.OTHER_PAIR], list(self.connector._last_quotes))

    async def test_an_answer_that_is_no_list_is_an_error(self):
        self.patch(self.dialect, "_read", lambda *_: (200, {"data": []}))
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.connector._update_quotes([self.PAIR])

    async def test_the_quote_time_may_be_60_seconds_away_and_not_more(self):
        self.assertEqual(60.0, CONSTANTS.WEBULL_QUOTE_MAX_AGE)
        # A time that is far ahead means that one of the clocks is wrong. Then nobody knows how old the prices are.
        for age_seconds, is_good in ((0, True), (50, True), (61, False), (3600, False), (-50, True), (-70, False)):
            with self.subTest(age_seconds=age_seconds):
                self.stand_in.set_quote(self.PAIR, 70, 71, age_seconds=age_seconds)
                self.assertEqual(is_good, await self.quote_after() is not None)

    async def test_the_last_traded_price_is_the_field_price(self):
        self.stand_in.set_quote(self.OTHER_PAIR, 5, 6)  # without a last trade
        pairs = [self.PAIR, self.OTHER_PAIR]
        for place in (self.connector, self.connector.order_book_tracker.data_source):
            with self.subTest(place=type(place).__name__):
                prices = await place.get_last_traded_prices(pairs)
                self.assertEqual(pairs, list(prices))
                self.assertEqual(70.25, prices[self.PAIR])
                self.assertTrue(math.isnan(prices[self.OTHER_PAIR]))  # the middle of bid and ask is no trade
        for price in ("0", "-1", "", None, 70.25):
            with self.subTest(price=price):
                self.assertIsNone((await self.quote_after(price=price)).book.last_price)
                self.assertTrue(math.isnan(await self.connector._get_last_traded_price(self.PAIR)))


class TestOldPrices(WebullConnectorTestCase):
    def assert_there_is_no_price(self, book: WebullOrderBook):
        self.assertTrue(self.ask_price().is_nan())
        self.assertEqual(([], []), (list(book.bid_entries()), list(book.ask_entries())))
        self.assertTrue(math.isnan(book.last_trade_price))
        with self.assertRaises(EnvironmentError):
            book.get_price(True)

    async def test_answers_with_an_old_quote_time_empty_the_book(self):
        self.patch(polled_constants, "PRICE_MAX_AGE", 1.0)
        await self.start_until_ready()
        book = self.connector.get_order_book(self.PAIR)
        self.stand_in.set_quote(self.PAIR, 80, 81, last="80.5", age_seconds=61)
        await self.until(lambda: self.ask_price().is_nan(), seconds=5)
        self.assert_there_is_no_price(book)
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.connector._get_last_traded_price(self.PAIR)
        self.assertEqual(6, self.ask_price(self.OTHER_PAIR))
        self.stand_in.set_quote(self.PAIR, 80, 81, last="80.5")
        await self.until(lambda: self.ask_price() == 81)

    async def test_a_quote_time_that_gets_too_old_while_it_is_shown_empties_the_book(self):
        await self.start_until_ready()
        book = self.connector.get_order_book(self.PAIR)
        self.patch(WebullExchange, "QUOTE_POLL_INTERVAL", 60)
        self.patch(CONSTANTS, "WEBULL_QUOTE_MAX_AGE", 1.0)
        await self.until(lambda: self.ask_price().is_nan(), seconds=5)
        self.assert_there_is_no_price(book)
        # By the time that has passed since the request it would still be good.
        self.assertFalse(self.connector._last_good_quote(self.PAIR).is_old)

    async def test_a_book_that_somebody_holds_gives_no_price_with_an_old_quote_time(self):
        """Nothing asks for prices or looks at the books here."""
        book = await self.connector.order_book_tracker.data_source.get_new_order_book(self.PAIR)
        self.assertEqual(71, book.get_price(True))
        self.patch(CONSTANTS, "WEBULL_QUOTE_MAX_AGE", -1.0)
        with self.assertRaises(EnvironmentError):
            book.get_price(True)
        self.assertEqual([], list(book.bid_entries()))
        self.assertTrue(math.isnan(book.last_trade_price))

    async def test_who_asks_for_a_price_with_an_old_quote_time_gets_a_new_one_at_once(self):
        """Nothing polls here. By the time that has passed since its request the quote is good for many seconds more."""
        self.patch(WebullExchange, "QUOTE_POLL_INTERVAL", -1.0)  # no quote is too new to be asked for again

        async def last_price():
            return await self.connector._get_last_traded_price(self.PAIR)

        async def last_price_of_a_new_book():
            source = self.connector.order_book_tracker.data_source
            return (await source.get_new_order_book(self.PAIR)).last_trade_price

        for read in (last_price, last_price_of_a_new_book):
            with self.subTest(read=read.__name__):
                self.connector._last_quotes.clear()
                self.stand_in.set_quote(self.PAIR, 70, 71, last="70.25", age_seconds=50)
                self.assertEqual(70.25, await read())
                asked = self.number_of_requests(SNAPSHOTS)
                self.stand_in.set_quote(self.PAIR, 80, 81, last="80.5")
                self.assertEqual(70.25, await read())
                self.assertEqual(asked, self.number_of_requests(SNAPSHOTS))
                with patch.object(CONSTANTS, "WEBULL_QUOTE_MAX_AGE", 40.0):
                    self.assertFalse(self.connector._last_good_quote(self.PAIR).is_old)
                    self.assertEqual(80.5, await read())
                self.assertEqual(asked + 1, self.number_of_requests(SNAPSHOTS))

    async def test_a_price_that_gets_too_old_while_others_are_asked_for_is_not_given(self):
        """45 pairs need three requests. After the last answer the prices of the first one are too old."""
        pairs = self.list_coins(45)
        for last, trading_pair in enumerate(pairs, start=1):
            self.stand_in.set_quote(trading_pair, last, last + 1, last=last)
        self.connector = self.new_connector(pairs)
        await self.connector._update_trading_rules()
        self.patch(polled_constants, "PRICE_MAX_AGE", 2.0)
        read = self.dialect._read

        def read_slowly(*args):
            time.sleep(0.8)
            return read(*args)

        with patch.object(self.dialect, "_read", read_slowly):
            with self.assertRaises(PolledAnswerIncompleteError):
                await self.connector.get_last_traded_prices(pairs)
            self.assertEqual(3, self.number_of_requests(SNAPSHOTS))
            # They all had an answer. As many as one request can have are no problem.
            self.assertEqual(45, len(self.connector._last_quotes))
            self.assertEqual({pairs[0]: 1, pairs[19]: 20}, await self.connector.get_last_traded_prices([pairs[0], pairs[19]]))

    async def test_who_asks_for_a_missing_price_gets_new_ones_for_the_others_too(self):
        """The ones that are still good could be too old when the answer is there."""
        self.patch(WebullExchange, "QUOTE_POLL_INTERVAL", -1.0)  # no quote is too new to be asked for again
        await self.connector._update_quotes([self.PAIR])
        self.stand_in.set_quote(self.PAIR, 80, 81, last="80.5")
        self.assertEqual({self.PAIR: 70.25}, await self.connector.get_last_traded_prices([self.PAIR]))
        self.assertEqual(
            {self.PAIR: 80.5, self.OTHER_PAIR: 5.25},
            await self.connector.get_last_traded_prices([self.PAIR, self.OTHER_PAIR]))
        # But not for one that is younger than the time between two polls.
        self.connector._last_quotes.pop(self.OTHER_PAIR)
        with patch.object(WebullExchange, "QUOTE_POLL_INTERVAL", 60):
            await self.connector.get_last_traded_prices([self.PAIR, self.OTHER_PAIR])
        self.assertEqual(
            ["BTCUSD", "BTCUSD,ETHUSD", "ETHUSD"],
            [request.parameters["symbols"] for request in self.stand_in.requests_for(SNAPSHOTS)])

    async def test_what_was_just_asked_for_is_not_asked_for_again_because_of_its_quote_time(self):
        """There is no price then until the next poll. That is due when the quote is older than the time between two polls."""
        self.patch(WebullExchange, "QUOTE_POLL_INTERVAL", 60)
        self.stand_in.set_quote(self.PAIR, 70, 71, last="70.25", age_seconds=50)
        self.assertEqual(70.25, await self.connector._get_last_traded_price(self.PAIR))
        self.patch(CONSTANTS, "WEBULL_QUOTE_MAX_AGE", 40.0)
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.connector._get_last_traded_price(self.PAIR)
        book = await self.connector.order_book_tracker.data_source.get_new_order_book(self.PAIR)
        self.assertEqual(([], []), (list(book.bid_entries()), list(book.ask_entries())))
        self.assertEqual(1, self.number_of_requests(SNAPSHOTS))

    async def test_a_new_answer_with_an_old_quote_time_too_gives_no_price_after_one_request(self):
        self.patch(WebullExchange, "QUOTE_POLL_INTERVAL", -1.0)  # no quote is too new to be asked for again
        self.stand_in.set_quote(self.PAIR, 70, 71, last="70.25", age_seconds=50)
        await self.connector._update_quotes([self.PAIR])
        asked = self.number_of_requests(SNAPSHOTS)
        self.patch(CONSTANTS, "WEBULL_QUOTE_MAX_AGE", 40.0)
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.connector._get_last_traded_price(self.PAIR)
        self.assertEqual(asked + 1, self.number_of_requests(SNAPSHOTS))
        book = await self.connector.order_book_tracker.data_source.get_new_order_book(self.PAIR)
        self.assertEqual(([], []), (list(book.bid_entries()), list(book.ask_entries())))
        self.assertEqual(asked + 2, self.number_of_requests(SNAPSHOTS))

    async def test_an_old_answer_empties_the_book(self):
        self.patch(polled_constants, "PRICE_MAX_AGE", 1.0)
        await self.start_until_ready()
        book = self.connector.get_order_book(self.PAIR)
        self.stand_in.stop()
        await self.until(lambda: self.ask_price().is_nan(), seconds=10)
        self.assert_there_is_no_price(book)

    async def test_an_error_leaves_the_last_prices_for_as_long_as_they_are_good(self):
        await self.connector._update_trading_rules()
        await self.connector._update_quotes([self.PAIR])
        quote = self.connector._last_good_quote(self.PAIR)
        self.stand_in.refuse_next(SNAPSHOTS, 429, "TOO_MANY")
        with self.assertRaises(PolledRefusalError):
            await self.update_quotes([self.PAIR])
        self.assertIs(quote, self.connector._last_good_quote(self.PAIR))


class TestQuestionsAboutAVolume(WebullConnectorTestCase):
    async def test_a_volume_question_raises_an_error(self):
        await self.start_until_ready()
        connector, book, one = self.connector, self.connector.get_order_book(self.PAIR), Decimal(1)
        for name in (
            "get_vwap_for_volume", "get_price_for_volume", "get_price_for_quote_volume", "get_quote_volume_for_base_amount",
            "get_volume_for_price", "get_quote_volume_for_price",
        ):
            with self.subTest(name):
                with self.assertRaises(PolledDepthNotAvailableError):
                    getattr(connector, name)(self.PAIR, True, one)
                with self.assertRaises(PolledDepthNotAvailableError):
                    getattr(book, name)(True, 1.0)
        for name in ("get_quote_price", "get_order_price"):
            with self.subTest(name), self.assertRaises(PolledDepthNotAvailableError):
                await getattr(connector, name)(self.PAIR, True, one)
        for name in ("simulate_buy", "simulate_sell"):
            with self.subTest(name), self.assertRaises(PolledDepthNotAvailableError):
                getattr(book, name)(1.0)
        # The best prices are no question about a volume.
        self.assertEqual(Decimal(71), connector.get_price(self.PAIR, True))
        self.assertEqual(Decimal(70), connector.get_price(self.PAIR, False))
        self.assertEqual(Decimal("70.5"), connector.get_mid_price(self.PAIR))
