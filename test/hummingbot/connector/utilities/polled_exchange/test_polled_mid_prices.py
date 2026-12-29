"""The API can ask for the value of several coins without starting the order book tracker."""

from decimal import Decimal, localcontext
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import PlainExchangeTestCase
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect
from types import SimpleNamespace

from hummingbot.connector.utilities.polled_exchange import (
    polled_constants as CONSTANTS,
    polled_exchange_base,
    polled_order_book_data_source,
)


class TestFreshMidPrices(PlainExchangeTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.connector._update_trading_rules()
        self.pairs = [self.PAIR, self.OTHER_PAIR]
        self.prices = self.connector.get_fresh_mid_prices
        clock = SimpleNamespace(monotonic=lambda: self.now)
        for module in (polled_exchange_base, polled_order_book_data_source):
            self.patch(module, "time", clock)

    def requests_for_prices(self):
        return [request.parameters["pairs"].split(",") for request in self.stand_in.requests_for(PlainDialect.QUOTES_PATH)]

    def advance_during_request(self, seconds):
        answer = self.stand_in.dialect.answer

        def answer_later(stand_in, request):
            if request.path == PlainDialect.QUOTES_PATH:
                self.now += seconds
            return answer(stand_in, request)

        self.patch(self.stand_in.dialect, "answer", answer_later)

    async def test_one_request_for_both_and_none_for_fresh_prices(self):
        self.assertEqual({}, await self.prices([]))
        self.assertEqual([], self.requests_for_prices())
        self.stand_in.set_quote(self.PAIR, "100.00000001", "100.00000002")
        expected = {self.PAIR: (Decimal("100.000000015"), 0.0), self.OTHER_PAIR: (Decimal("5.5"), 0.0)}
        prices = await self.prices(self.pairs)
        self.assertEqual(expected, prices)
        for mid, age in prices.values():
            self.assertIsInstance(mid, Decimal)
            self.assertIsInstance(age, float)
        self.stand_in.set_quote(self.OTHER_PAIR, 10, 11)
        self.assertEqual(expected, await self.prices(self.pairs))
        self.assertEqual([self.pairs], self.requests_for_prices())

    async def test_a_crossed_book_is_left_out_and_only_that_pair_is_asked_for_again(self):
        self.stand_in.set_quote(self.PAIR, 102, 101, last=100)
        self.assertEqual({self.OTHER_PAIR: (Decimal("5.5"), 0.0)}, await self.prices(self.pairs))
        self.now += 3
        self.stand_in.set_quote(self.PAIR, 102, 104)
        self.assertEqual({self.PAIR: (Decimal(103), 0.0), self.OTHER_PAIR: (Decimal("5.5"), 3.0)},
                         await self.prices(self.pairs))
        self.assertEqual([self.pairs, [self.PAIR]], self.requests_for_prices())

    async def test_a_sum_too_large_for_decimal_does_not_cost_the_other_pair_its_price(self):
        self.stand_in.set_quote(self.PAIR, 8000, 9000)
        await self.connector._update_quotes(self.pairs)
        with localcontext() as context:
            context.Emax = 3
            self.assertEqual({self.OTHER_PAIR: (Decimal("5.5"), 0.0)}, await self.prices(self.pairs))

    async def test_a_failed_request_leaves_only_the_still_fresh_price(self):
        await self.prices([self.PAIR])
        self.now += CONSTANTS.PRICE_MAX_AGE
        await self.prices([self.OTHER_PAIR])
        self.now += 1
        self.stand_in.refuse_next(PlainDialect.QUOTES_PATH, 503, "BUSY")
        self.assertEqual({self.OTHER_PAIR: (Decimal("5.5"), 1.0)}, await self.prices(self.pairs))
        self.assertEqual([[self.PAIR], [self.OTHER_PAIR], [self.PAIR]], self.requests_for_prices())

    async def test_age_includes_the_wait_for_the_answer_and_keeps_running_until_a_new_request(self):
        self.advance_during_request(2.0)
        self.stand_in.set_quote(self.PAIR, 100, 101, age_seconds=3600)
        self.assertEqual({self.PAIR: (Decimal("100.5"), 2.0)}, await self.prices([self.PAIR]))
        self.now += CONSTANTS.PRICE_MAX_AGE - 2
        self.stand_in.set_quote(self.PAIR, 110, 111)
        self.assertEqual({self.PAIR: (Decimal("100.5"), CONSTANTS.PRICE_MAX_AGE)}, await self.prices([self.PAIR]))
        self.assertEqual([[self.PAIR]], self.requests_for_prices())
        self.now += 0.5
        self.assertEqual({self.PAIR: (Decimal("110.5"), 2.0)}, await self.prices([self.PAIR]))
        self.assertEqual([[self.PAIR], [self.PAIR]], self.requests_for_prices())

    async def test_a_quote_that_expires_while_another_is_requested_is_left_out(self):
        await self.prices([self.PAIR])
        self.now += CONSTANTS.PRICE_MAX_AGE - 1
        self.advance_during_request(2.0)
        self.assertEqual({self.OTHER_PAIR: (Decimal("5.5"), 2.0)}, await self.prices(self.pairs))
        self.assertEqual([[self.PAIR], [self.OTHER_PAIR]], self.requests_for_prices())
        self.stand_in.set_quote(self.PAIR, 110, 111)
        self.assertEqual({self.PAIR: (Decimal("110.5"), 2.0), self.OTHER_PAIR: (Decimal("5.5"), 4.0)},
                         await self.prices(self.pairs))
        self.assertEqual([[self.PAIR], [self.OTHER_PAIR], [self.PAIR]], self.requests_for_prices())
