"""A connector whose order books have the best prices only: it says those, and refuses each question about volumes."""

from decimal import Decimal
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import (
    PlainExchangeTestCase,
    PlainExchangeWithDepth,
    PlainPolledExchange,
)

from hummingbot.connector.exchange_base import ExchangeBase
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledDepthNotAvailableError
from hummingbot.core.data_type.common import PriceType

# The six methods, each with the name of its last parameter and a number for it.
QUESTIONS = (
    ("get_vwap_for_volume", "volume", Decimal("0.5")),
    ("get_price_for_quote_volume", "volume", Decimal("50")),
    ("get_price_for_volume", "volume", Decimal("0.5")),
    ("get_quote_volume_for_base_amount", "base_amount", Decimal("0.5")),
    ("get_volume_for_price", "price", Decimal("101")),
    ("get_quote_volume_for_price", "price", Decimal("101")),
)


class TestAConnectorWithTheBestPricesOnly(PlainExchangeTestCase):
    CONNECTOR = PlainPolledExchange

    def assert_each_question_is_refused(self):
        for name, parameter, number in QUESTIONS:
            for is_buy in (True, False):
                with self.subTest(name, is_buy=is_buy):
                    with self.assertRaises(PolledDepthNotAvailableError) as raised:
                        getattr(self.connector, name)(self.PAIR, is_buy, number)
                    self.assertEqual(
                        "The order books of plain_polled have the best bid and the best ask only, so they say nothing about "
                        "volumes.", str(raised.exception))
                    with self.assertRaises(PolledDepthNotAvailableError):
                        getattr(self.connector, name)(trading_pair=self.PAIR, is_buy=is_buy, **{parameter: number})

    async def test_each_question_about_volumes_is_refused(self):
        await self.start_until_ready()
        self.assertIn(self.PAIR, self.connector.order_books)
        self.assert_each_question_is_refused()

    async def test_so_it_is_before_there_is_an_order_book(self):
        """Nobody reads the book for that. Otherwise the error would be another one here."""
        self.assertEqual({}, self.connector.order_books)
        self.assert_each_question_is_refused()

    async def test_the_two_questions_of_hummingbot_that_go_through_these_are_refused_too(self):
        await self.start_until_ready()
        for question in (self.connector.get_quote_price, self.connector.get_order_price):
            for is_buy in (True, False):
                with self.subTest(question.__name__, is_buy=is_buy):
                    with self.assertRaises(PolledDepthNotAvailableError):
                        await question(self.PAIR, is_buy, Decimal("0.5"))

    async def test_the_middle_the_best_bid_and_the_best_ask_are_there(self):
        await self.start_until_ready()
        self.assertEqual(
            (Decimal(101), Decimal(100), Decimal("100.5")),
            (self.connector.get_price(self.PAIR, True), self.connector.get_price(self.PAIR, False),
             self.connector.get_mid_price(self.PAIR)))
        for price_type, price in (
                (PriceType.BestBid, Decimal(100)), (PriceType.BestAsk, Decimal(101)), (PriceType.MidPrice, Decimal("100.5"))):
            with self.subTest(price_type):
                self.assertEqual(price, self.connector.get_price_by_type(self.PAIR, price_type))

    async def test_the_last_price_is_there(self):
        await self.start_until_ready()
        await self.until(
            lambda: self.connector.get_price_by_type(self.OTHER_PAIR, PriceType.LastTrade) == Decimal("5.25"))


class TestAConnectorWithDepth(PlainExchangeTestCase):
    CONNECTOR = PlainExchangeWithDepth

    @staticmethod
    def numbers_of(answer):
        """As texts: a number that is not known is a NaN, which is not equal to itself."""
        return [str(number) for number in (
            answer.query_price, answer.query_volume, answer.result_price, answer.result_volume)]

    async def test_each_question_about_volumes_has_the_answer_that_hummingbot_gives(self):
        await self.start_until_ready()
        for name, parameter, number in QUESTIONS:
            for is_buy in (True, False):
                with self.subTest(name, is_buy=is_buy):
                    expected = self.numbers_of(getattr(ExchangeBase, name)(self.connector, self.PAIR, is_buy, number))
                    ask = getattr(self.connector, name)
                    self.assertEqual(expected, self.numbers_of(ask(self.PAIR, is_buy, number)))
                    self.assertEqual(expected, self.numbers_of(
                        ask(trading_pair=self.PAIR, is_buy=is_buy, **{parameter: number})))

    async def test_these_answers_come_from_the_order_book(self):
        """It has 1 COIN for 101 USD on the side of the asks."""
        await self.start_until_ready()
        half = Decimal("0.5")
        self.assertEqual(Decimal(101), self.connector.get_vwap_for_volume(self.PAIR, True, half).result_price)
        self.assertEqual(Decimal(101), self.connector.get_price_for_volume(self.PAIR, True, half).result_price)
        self.assertEqual(
            Decimal("50.5"), self.connector.get_quote_volume_for_base_amount(self.PAIR, True, half).result_volume)
        self.assertEqual(Decimal(1), self.connector.get_volume_for_price(self.PAIR, True, Decimal(101)).result_volume)
        self.assertEqual(Decimal(101), await self.connector.get_quote_price(self.PAIR, True, half))
