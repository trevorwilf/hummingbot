"""What the connector makes of the instruments and the balances of the exchange, and what it says about itself."""

import asyncio
import json
import time
import traceback
import unittest
from decimal import Decimal
from test.hummingbot.connector.exchange.crypto_com.crypto_com_dialect import (
    DOCUMENTED_BALANCE,
    DOCUMENTED_INSTRUMENT,
    CryptoComDialect,
    CryptoComExchangeTestCase,
    spot_instrument,
)
from types import SimpleNamespace
from unittest.mock import AsyncMock

from hummingbot.connector.exchange.crypto_com import (
    crypto_com_constants as CONSTANTS,
    crypto_com_web_utils as web_utils,
)
from hummingbot.connector.exchange.crypto_com.crypto_com_exchange import CryptoComExchange
from hummingbot.connector.utilities.polled_exchange import polled_exchange_base
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledRefusalError,
)
from hummingbot.core.data_type.common import OrderType
from hummingbot.core.event.event_logger import EventLogger
from hummingbot.core.event.events import MarketEvent
from hummingbot.core.web_assistant.connections.data_types import RESTResponse

INSTRUMENTS_PATH, BALANCES_PATH = CryptoComDialect.INSTRUMENTS_PATH, CryptoComDialect.BALANCES_PATH

# The one that the connector really has. CryptoComExchangeTestCase replaces it for each test.
BALANCE_POLL_INTERVAL = CryptoComExchange.BALANCE_POLL_INTERVAL

# None of these is a number that somebody can calculate with. The long one is too large for a Decimal.
UNREADABLE_NUMBERS = (None, "", "abc", "NaN", "Infinity", "1e9999999999999999999", True, [], {})


class TestPaths(unittest.TestCase):
    def test_the_paths_of_the_dialect_are_the_ones_of_the_connector(self):
        for path, method in (
            (INSTRUMENTS_PATH, CONSTANTS.INSTRUMENTS_METHOD), (CryptoComDialect.BOOK_PATH, CONSTANTS.BOOK_METHOD)):
            self.assertEqual(f"https://api.crypto.com{path}", f"{CONSTANTS.REST_URL}/{method}")


class TestWhatTheConnectorSays(CryptoComExchangeTestCase):
    async def test_its_attributes_are_the_ones_of_the_specification(self):
        self.assertEqual(
            (False, False, 5.0, 2.0, 30.0),
            (CryptoComExchange.ORDER_BOOK_IS_BEST_PRICES_ONLY, CryptoComExchange.MARKET_DATA_NEEDS_KEYS,
             CryptoComExchange.ORDER_POLL_INTERVAL, CryptoComExchange.QUOTE_POLL_INTERVAL, BALANCE_POLL_INTERVAL))
        self.assertIs(True, CryptoComExchange.CAN_CANCEL_BY_CLIENT_ORDER_ID)
        self.assertEqual([OrderType.LIMIT, OrderType.LIMIT_MAKER], self.connector.supported_order_types())
        self.assertEqual(
            ("crypto_com", "", 36),
            (self.connector.name, self.connector.client_order_id_prefix, self.connector.client_order_id_max_length))
        self.assertLessEqual(len(self.connector._new_client_order_id()), 36)
        self.assertIs(CONSTANTS.RATE_LIMITS, self.connector.rate_limits_rules)

    async def test_only_the_documented_answer_means_that_an_order_is_not_found(self):
        self.assertTrue(CryptoComExchange.ONLY_NOT_FOUND_LOSES_AN_ORDER)
        self.assertTrue(CryptoComExchange.RECOGNIZES_NOT_FOUND_ORDERS)
        for error, is_not_found in (
            (PolledRefusalError(200, "40401", "NOT_FOUND"), True), (PolledRefusalError(500, "40401", "NOT_FOUND"), False),
            (PolledRefusalError(404, "", "40401"), False), (PolledRefusalError(200, "316", "NO_ACTIVE_ORDER"), False),
            (PolledAnswerIncompleteError("40401"), False), (PolledAuthError("40401"), False), (asyncio.TimeoutError(), False),
        ):
            with self.subTest(error=repr(error)):
                self.assertIs(is_not_found, self.connector._is_order_not_found_during_status_update_error(error))
                self.assertFalse(self.connector._is_order_not_found_during_cancelation_error(error))

    async def test_an_order_is_refused_before_anything_is_sent(self):
        """
        Without fees, also if there is all else that the shared base wants to have before it sends one: rule, price, funds and
        a save. A connector looks for its fees in the settings of the bot, for some of them only when it is made.
        """
        del self.settings_of_this_test()[CONSTANTS.EXCHANGE_NAME]
        self.connector = self.new_connector([self.PAIR, self.OTHER_PAIR])
        self.patch(self.connector, "_commit_tracking_states", return_value=True)
        self.connector._set_current_timestamp(self.now)
        await self.connector._update_trading_rules()
        await self.connector._update_quotes([self.PAIR])
        await self.connector._update_balances()
        self.assertEqual(
            (2, 900), (self.connector.get_available_balance("COIN"), self.connector.get_available_balance("USD")))
        self.stand_in.requests.clear()
        failed = EventLogger()
        self.connector.add_listener(MarketEvent.OrderFailure, failed)
        for start, error_type, reason in (
            (self.connector.sell, "OrderNotSentError", "The bot has no fee for crypto_com"),
            # Without a fee nobody knows what the order can cost.
            (self.connector.buy, "NotImplementedError", "The bot has no fees for crypto_com"),
        ):
            with self.subTest(error_type=error_type):
                order_id = start(self.PAIR, Decimal(1), OrderType.LIMIT, Decimal(99))
                await self.until(lambda: order_id in [event.order_id for event in failed.event_log])
                self.assertEqual(error_type, failed.event_log[-1].error_type)
                self.assertIn(reason, failed.event_log[-1].error_message)
                self.assertTrue(self.connector._order_tracker.all_orders[order_id].is_failure)
        self.assertEqual({}, self.connector.in_flight_orders)
        self.assertEqual([], self.stand_in.requests)


class TestRules(CryptoComExchangeTestCase):
    async def rules_of(self, *instruments):
        """The rules by pair. The names of the pairs are always the same ones."""
        self.dialect.instruments = list(instruments)
        await self.connector._update_trading_rules()
        self.assertEqual(sorted(self.connector.trading_rules), sorted(await self.connector.all_trading_pairs()))
        return dict(self.connector.trading_rules)

    async def assert_no_rule(self, instrument):
        """And it takes none from another one."""
        self.assertEqual(["GOOD-USD"], list(await self.rules_of(instrument, spot_instrument("GOOD"))))

    async def test_a_perpetual_that_is_tradable_against_usd_gets_no_rule(self):
        self.assertEqual(
            (True, "USD", "PERPETUAL_SWAP"),
            tuple(DOCUMENTED_INSTRUMENT[name] for name in ("tradable", "quote_ccy", "inst_type")))
        await self.assert_no_rule(DOCUMENTED_INSTRUMENT)
        # Nor does it get into the way of the spot instrument with the same two currencies.
        spot = spot_instrument("BTC", price_tick_size="0.01")
        for instruments in ((DOCUMENTED_INSTRUMENT, spot), (spot, DOCUMENTED_INSTRUMENT)):
            rules = await self.rules_of(*instruments)
            self.assertEqual(["BTC-USD"], list(rules))
            self.assertEqual(Decimal("0.01"), rules["BTC-USD"].min_price_increment)
            self.assertEqual("BTC_USD", await self.connector.exchange_symbol_associated_to_pair("BTC-USD"))

    async def test_an_instrument_of_an_unknown_type_gets_no_rule(self):
        for inst_type in ("SPOT", "ccy_pair", "CCY_PAIR ", "FUTURE", "", None, ["CCY_PAIR"]):
            with self.subTest(inst_type=inst_type):
                await self.assert_no_rule(spot_instrument("COIN", inst_type=inst_type))
        without_type = spot_instrument("COIN")
        del without_type["inst_type"]
        await self.assert_no_rule(without_type)

    async def test_an_instrument_that_is_not_tradable_gets_no_rule(self):
        for tradable in (False, None, "true", "false", 1):
            with self.subTest(tradable=tradable):
                await self.assert_no_rule(spot_instrument("COIN", tradable=tradable))

    async def test_an_instrument_against_another_currency_or_without_one_gets_no_rule(self):
        for changes in (
            {"quote_ccy": "USDT"}, {"quote_ccy": "usd"}, {"quote_ccy": ""}, {"quote_ccy": None}, {"base_ccy": ""},
            {"base_ccy": None}, {"base_ccy": ["COIN"]}, {"symbol": ""}, {"symbol": None},
        ):
            with self.subTest(changes=changes):
                await self.assert_no_rule(spot_instrument("COIN", **changes))

    async def test_an_instrument_that_lacks_a_field_gets_no_rule(self):
        """Not the same as a field that is null: nothing may be made up for what the exchange does not say."""
        for name in ("symbol", "inst_type", "tradable", "base_ccy", "quote_ccy", "price_tick_size", "qty_tick_size"):
            instrument = spot_instrument("COIN")
            del instrument[name]
            with self.subTest(name=name):
                await self.assert_no_rule(instrument)

    async def test_the_name_of_a_pair_comes_from_its_currencies_and_the_symbol_is_sent_as_given(self):
        symbol = "X/Y.USDT_EUR"  # whoever cuts it gets another pair
        self.stand_in.set_quote(symbol, 7, 8, last="7.5")
        self.assertEqual(["COIN-USD"], list(await self.rules_of(spot_instrument("COIN", symbol=symbol))))
        self.assertEqual(symbol, await self.connector.exchange_symbol_associated_to_pair("COIN-USD"))
        await self.connector._update_quotes(["COIN-USD"])
        request, = self.stand_in.requests_for(CryptoComDialect.BOOK_PATH)
        self.assertEqual(symbol, request.parameters["instrument_name"])
        self.assertEqual(Decimal("7.5"), self.connector._last_good_quote("COIN-USD").book.last_price)

    async def test_the_steps_are_the_ones_of_the_exchange(self):
        # As texts, like all numbers in the examples, and as numbers.
        for price_step, amount_step in (("0.05", "0.002"), (0.05, 0.002)):
            rule = (await self.rules_of(
                spot_instrument("COIN", price_tick_size=price_step, qty_tick_size=amount_step)))["COIN-USD"]
            self.assertEqual(
                (Decimal("0.05"), Decimal("0.002"), Decimal("0.002")),
                (rule.min_price_increment, rule.min_base_amount_increment, rule.min_order_size))
            self.assertEqual((True, False), (rule.supports_limit_orders, rule.supports_market_orders))
            self.assertEqual(Decimal("1.234"), self.connector.quantize_order_amount("COIN-USD", Decimal("1.2359")))

    async def test_an_amount_step_is_never_finer_than_the_one_of_the_bot(self):
        for exchange_step, amount_step in (
            ("0.00000001", "0.00000001"), ("0.000000001", "0.00000001"), ("0.0000000025", "0.00000001"),
            ("0.00000002", "0.00000002"), ("1000", "1000"),
            # Every step that is not finer is the one in use, also if it is no multiple of the one of the bot, or a huge one.
            ("0.000000015", "0.000000015"), ("1E+40", "1E+40"),
        ):
            with self.subTest(exchange_step=exchange_step):
                rule = (await self.rules_of(spot_instrument("COIN", qty_tick_size=exchange_step)))["COIN-USD"]
                self.assertEqual(
                    (Decimal(amount_step), Decimal(amount_step)), (rule.min_base_amount_increment, rule.min_order_size))
        self.assertEqual(0, self.connector.quantize_order_amount("COIN-USD", Decimal(1000)))  # with the huge one: no order
        # An amount in steps of the bot would be none in steps of the exchange.
        await self.assert_no_rule(spot_instrument("COIN", qty_tick_size="0.000000003"))

    async def test_an_instrument_whose_steps_cannot_be_read_gets_no_rule(self):
        for name in ("price_tick_size", "qty_tick_size"):
            for value in (*UNREADABLE_NUMBERS, "0", "-0.01"):
                with self.subTest(name=name, value=value):
                    await self.assert_no_rule(spot_instrument("COIN", **{name: value}))
        await self.assert_no_rule(spot_instrument("COIN", qty_tick_size="1E-400"))  # too small for a number of the market

    async def test_a_currency_with_a_hyphen_gets_no_rule(self):
        """The bot cuts the name of a pair at the hyphen, and would fail for all pairs."""
        await self.assert_no_rule(spot_instrument("CO-IN"))

    async def test_what_has_two_meanings_gets_no_rule(self):
        for instruments in (
            (spot_instrument("COIN"), spot_instrument("COIN", symbol="COIN_USD_2")),
            (spot_instrument("COIN"), spot_instrument("OTHER", symbol="COIN_USD")),
        ):
            rules = await self.rules_of(*instruments, spot_instrument("GOOD"))
            self.assertEqual(["GOOD-USD"], list(rules))
        # The same one twice is clear. Two pages of a list can overlap.
        self.assertEqual(["COIN-USD"], list(await self.rules_of(spot_instrument("COIN"), spot_instrument("COIN"))))

    async def test_a_symbol_whose_rows_say_different_things_gets_no_rule(self):
        for changes in (
            {"tradable": False}, {"inst_type": "PERPETUAL_SWAP"}, {"quote_ccy": "USDT"}, {"price_tick_size": "0.05"},
            {"qty_tick_size": "0.002"}, {"price_tick_size": None},
        ):
            rows = spot_instrument("COIN"), spot_instrument("COIN", **changes)
            for one, other in (rows, reversed(rows)):
                with self.subTest(changes=changes, first=one):
                    self.assertEqual(["GOOD-USD"], list(await self.rules_of(one, spot_instrument("GOOD"), other)))
        # The same steps in other words, and a field that this connector does not use, are no difference.
        again = spot_instrument("COIN", price_tick_size="0.010", last_updated_time=7)
        self.assertEqual(["COIN-USD"], list(await self.rules_of(spot_instrument("COIN"), again)))

    async def test_all_pages_of_the_list_are_read(self):
        self.dialect.page_size = 1
        self.assertEqual(
            ["COIN-USD", "OTHER-USD"], list(await self.rules_of(spot_instrument("COIN"), spot_instrument("OTHER"))))
        self.assertEqual(
            [{}, {"cursor": "1"}], [request.parameters for request in self.stand_in.requests_for(INSTRUMENTS_PATH)])
        for no_cursor in ("", None):
            self.dialect.results[INSTRUMENTS_PATH] = {"data": [spot_instrument("COIN")], "next_cursor": no_cursor}
            await self.connector._update_trading_rules()
            self.assertEqual(["COIN-USD"], list(self.connector.trading_rules))

    async def test_a_list_that_does_not_end_or_cannot_be_read_changes_no_rule(self):
        self.patch(CONSTANTS, "MAX_INSTRUMENT_PAGES", 3)
        await self.connector._update_trading_rules()
        for result, requests in (
            ({"data": [spot_instrument("NEW")], "next_cursor": "again"}, 3), ({"data": None}, 1), ({"data": ["COIN_USD"]}, 1),
            ({}, 1), (None, 1), ([], 1),
            # The documentation has a text as the cursor. None of these says that there is no other page.
            *(({"data": [spot_instrument("NEW")], "next_cursor": cursor}, 1) for cursor in (False, True, 0, 7, [], {})),
        ):
            with self.subTest(result=result):
                self.dialect.results[INSTRUMENTS_PATH] = result
                asked = len(self.stand_in.requests)
                with self.assertRaises(PolledAnswerIncompleteError):
                    await self.connector._update_trading_rules()
                self.assertEqual(asked + requests, len(self.stand_in.requests))
                self.assertEqual([self.PAIR, self.OTHER_PAIR], list(self.connector.trading_rules))
        self.dialect.results.clear()
        self.stand_in.refuse_next(INSTRUMENTS_PATH, 500, "50001")
        with self.assertRaises(PolledRefusalError):
            await self.connector._update_trading_rules()
        self.assertEqual([self.PAIR, self.OTHER_PAIR], list(self.connector.trading_rules))

    async def test_a_later_page_that_fails_changes_no_rule_and_no_symbol(self):
        await self.connector._update_trading_rules()
        symbols = dict(await self.connector.trading_pair_symbol_map())
        self.dialect.instruments = [spot_instrument("COIN", price_tick_size="0.5"), spot_instrument("NEW")]
        self.dialect.page_size = 1
        for expected, make_fault in (
            (PolledAnswerIncompleteError, lambda: self.stand_in.truncate_next_list(INSTRUMENTS_PATH)),
            (PolledRefusalError, lambda: self.stand_in.refuse_next(INSTRUMENTS_PATH, 500, "50001")),
        ):
            with self.subTest(expected=expected):
                self.stand_in.requests.clear()
                self.stand_in.change_next_answer(INSTRUMENTS_PATH)  # the first page comes as it is
                make_fault()
                with self.assertRaises(expected):
                    await self.connector._update_trading_rules()
                self.assertEqual([{}, {"cursor": "1"}], [request.parameters for request in self.stand_in.requests])
                self.assertEqual([self.PAIR, self.OTHER_PAIR], list(self.connector.trading_rules))
                self.assertEqual(Decimal("0.01"), self.connector.trading_rules[self.PAIR].min_price_increment)
                self.assertEqual(symbols, dict(await self.connector.trading_pair_symbol_map()))
        await self.connector._update_trading_rules()  # without a fault the same pages are taken
        self.assertEqual([self.PAIR, "NEW-USD"], list(self.connector.trading_rules))
        self.assertEqual(Decimal("0.5"), self.connector.trading_rules[self.PAIR].min_price_increment)

    async def test_the_rules_and_the_symbols_are_the_ones_of_the_last_list(self):
        """At each start two ask for the list at once. The one who asks first is answered last here."""
        for first, second, requests in (
            ("trading_pair_symbol_map", "_update_trading_rules", 2), ("_update_trading_rules", "_update_trading_rules", 2),
            ("_update_trading_rules", "trading_pair_symbol_map", 1),
        ):
            with self.subTest(first=first, second=second):
                connector, may_go_on, lists = self.new_connector([self.PAIR]), asyncio.Event(), []
                request_list = connector._make_trading_rules_request

                async def request_list_and_wait():
                    instruments = await request_list()
                    lists.append(instruments)
                    if len(lists) == 1:
                        await may_go_on.wait()
                    return instruments

                self.patch(connector, "_make_trading_rules_request", request_list_and_wait)
                self.dialect.instruments = [spot_instrument("COIN")]
                earlier = asyncio.ensure_future(getattr(connector, first)())
                await self.until(lambda: lists)
                self.dialect.instruments = [spot_instrument("COIN", symbol="COIN_USD_2", price_tick_size="0.05")]
                later = asyncio.ensure_future(getattr(connector, second)())
                await asyncio.wait({later}, timeout=0.2)  # time enough to overtake the earlier one
                may_go_on.set()
                await asyncio.gather(earlier, later)
                self.assertEqual(requests, len(lists))
                symbol, price_step = (("COIN_USD", "0.01"), ("COIN_USD_2", "0.05"))[requests - 1]
                self.assertEqual(symbol, await connector.exchange_symbol_associated_to_pair(self.PAIR))
                self.assertEqual(Decimal(price_step), connector.trading_rules[self.PAIR].min_price_increment)

    async def test_a_list_that_never_comes_is_given_up(self):
        """Whoever needs the list waits for the one who is reading it. So one lost answer must not hold up all of them."""
        self.patch(CONSTANTS, "CRYPTO_COM_INSTRUMENTS_REQUEST_TIMEOUT", 0.5)
        self.stand_in.drop_next_request(INSTRUMENTS_PATH)
        losing = asyncio.ensure_future(self.connector._update_trading_rules())
        await self.until(lambda: self.stand_in.requests)
        self.assertEqual([self.PAIR, self.OTHER_PAIR], await self.connector.all_trading_pairs())
        with self.assertRaises(asyncio.TimeoutError):
            await losing
        self.assertEqual(2, len(self.stand_in.requests))

    async def test_a_pair_that_is_no_longer_tradable_loses_its_rule_and_is_not_asked_for(self):
        await self.connector._update_trading_rules()
        rules = await self.rules_of(spot_instrument("COIN", tradable=False), spot_instrument("OTHER"))
        self.assertEqual([self.OTHER_PAIR], list(rules))
        await self.connector._update_quotes([self.PAIR, self.OTHER_PAIR])
        self.assertEqual(
            [self.OTHER_SYMBOL],
            [request.parameters["instrument_name"] for request in self.stand_in.requests_for(CryptoComDialect.BOOK_PATH)])


class TestBalances(CryptoComExchangeTestCase):
    @staticmethod
    def entry(token="USD", quantity="100", reserved="30", **changes):
        """Of position_balances."""
        return {
            **DOCUMENTED_BALANCE["position_balances"][0], "instrument_name": token, "quantity": quantity,
            "reserved_qty": reserved, **changes}

    async def read(self, *entries, **changes):
        """Totals and available amounts, if these are the entries of the account."""
        self.dialect.results[BALANCES_PATH] = {
            "data": [{**DOCUMENTED_BALANCE, "position_balances": list(entries), **changes}]}
        await self.connector._update_balances()
        return self.connector.get_all_balances(), dict(self.connector.available_balances)

    async def test_the_documented_answer(self):
        amounts = {"CRO": Decimal("24422.72427884"), "USD": Decimal("3113.50747209")}
        self.assertEqual((amounts, amounts), await self.read(*DOCUMENTED_BALANCE["position_balances"]))

    async def test_generation_belongs_to_each_applied_balance(self):
        generation = self.connector.balance_generation
        self.assertIsNone(generation("USD"))
        self.assertIsNone(generation("COIN"))
        clock = self.patch(self.connector, "_time", return_value=30.125)
        await self.connector._update_balances()
        self.assertEqual((30.125, 30.125), (generation("USD"), generation("COIN")))
        clock.return_value = 40.0
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.read(self.entry(), self.entry("COIN", reserved=None))
        self.assertEqual((30.125, 30.125), (generation("USD"), generation("COIN")))
        await self.read(self.entry())
        self.assertEqual(40.0, generation("USD"))
        self.assertEqual(0, self.connector.get_balance("COIN"))
        self.assertEqual(40.0, generation("COIN"))
        self.patch(CryptoComExchange, "BALANCE_POLL_INTERVAL", BALANCE_POLL_INTERVAL)
        clock.return_value = 41.0
        asked = len(self.stand_in.requests)
        await self.connector._update_balances()
        self.assertEqual(40.0, generation("USD"))
        self.assertEqual(asked, len(self.stand_in.requests))

    async def test_the_available_amount_is_the_quantity_less_the_reserved_one(self):
        self.stand_in.set_balance("USD", "1000.50", "900.25")
        await self.connector._update_balances()
        self.assertEqual({"USD": Decimal("1000.50"), "COIN": Decimal(3)}, self.connector.get_all_balances())
        self.assertEqual(Decimal("900.25"), self.connector.get_available_balance("USD"))
        self.assertEqual(Decimal(2), self.connector.get_available_balance("COIN"))
        # This is what the exchange has said. It gives no available amount.
        entries = self.dialect._balance(self.stand_in)["position_balances"]
        self.assertEqual(
            [("1000.50", "100.25"), ("3", "1")], [(entry["quantity"], entry["reserved_qty"]) for entry in entries])
        # As numbers and not as texts, too.
        self.assertEqual(({"USD": Decimal("0.3")}, {"USD": Decimal("0.2")}), await self.read(self.entry("USD", 0.3, 0.1)))

    async def test_no_figure_about_margin_and_no_isolated_position_is_used(self):
        isolated = {**DOCUMENTED_BALANCE, "position_balances": [self.entry("USD", "700", "0"), self.entry("FAR", "5", "0")]}
        for figure in ("4721.05898582", "0", None):
            with self.subTest(figure=figure):
                self.assertEqual(({"USD": Decimal(100)}, {"USD": Decimal(70)}), await self.read(
                    self.entry("USD", "100", "30", max_withdrawal_balance="99999", market_value="99999"),
                    total_available_balance=figure, total_cash_balance=figure, isolated_positions=[isolated]))

    async def test_an_available_amount_is_never_rounded_up(self):
        """A Decimal keeps 28 digits, and would make 0.12345679 of the end of this one."""
        _, available = await self.read(self.entry("USD", "12345678901234567890.1234567899", "0.0000000001"))
        self.assertEqual(Decimal("12345678901234567890.12345678"), available["USD"])

    async def test_an_answer_that_is_not_clear_changes_nothing(self):
        await self.connector._update_balances()
        lacks_reserved = self.entry()
        del lacks_reserved["reserved_qty"]
        good = self.entry("GOOD")
        for entries in (
            *([good, self.entry(quantity=value)] for value in UNREADABLE_NUMBERS),
            *([good, self.entry(reserved=value)] for value in UNREADABLE_NUMBERS),
            [good, lacks_reserved], [good, self.entry(reserved="-1")], [good, self.entry(token="")], [good, self.entry(token=None)],
            [good, self.entry(quantity="1", reserved="-1E-28")],  # with 28 digits the available amount is 1, as if all were well
            [good, good], ["USD"],
        ):
            with self.subTest(entries=entries), self.assertRaises(PolledAnswerIncompleteError):
                await self.read(*entries)
        for result in (
            {"data": []}, {"data": None}, {}, None, {"data": [{**DOCUMENTED_BALANCE, "position_balances": None}]},
            {"data": [DOCUMENTED_BALANCE, DOCUMENTED_BALANCE]},
        ):
            self.dialect.results[BALANCES_PATH] = result
            with self.subTest(result=result), self.assertRaises(PolledAnswerIncompleteError):
                await self.connector._update_balances()
        self.assertEqual({"USD": Decimal(1000), "COIN": Decimal(3)}, self.connector.get_all_balances())
        self.assertEqual({"USD": Decimal(900), "COIN": Decimal(2)}, self.connector.available_balances)

    async def test_an_account_without_money_can_be_read(self):
        self.patch(self.connector, "_time", return_value=12.5)
        self.assertEqual(({}, {}), await self.read())
        for asset in ("COIN", "USD"):
            self.assertEqual(0, self.connector.get_balance(asset))
            self.assertEqual(12.5, self.connector.balance_generation(asset))
        self.assertTrue(self.connector.status_dict["user_stream_initialized"])

    async def test_a_key_that_is_refused_makes_the_connector_not_ready(self):
        await self.start_until_ready()
        for status, code in ((401, "40101"), (400, "40102"), (401, "40103"), (401, "40104"), (401, "99999")):
            with self.subTest(status=status, code=code):
                self.stand_in.refuse_next(BALANCES_PATH, status, code)
                with self.assertRaises(PolledAuthError) as caught:
                    await self.connector._update_balances()
                self.assertEqual([], [secret for secret in self.stand_in.secrets() if secret in str(caught.exception)])
                self.assertFalse(self.connector.ready)
                await self.connector._update_balances()
                self.assertTrue(self.connector.ready)
        # Not only if the stand-in is told so, but also for a signature that is wrong.
        self.dialect.secret = "FAKE-SECRET-another-one"
        with self.assertRaises(PolledAuthError):
            await self.connector._update_balances()
        self.assertFalse(self.connector.ready)

    async def test_another_error_says_nothing_about_the_key(self):
        await self.start_until_ready()
        for status, code in ((429, "42901"), (500, "50001"), (400, "202"), (200, "40401"), (408, "40801")):
            with self.subTest(status=status, code=code):
                self.stand_in.refuse_next(BALANCES_PATH, status, code)
                with self.assertRaises(PolledRefusalError) as caught:
                    await self.connector._update_balances()
                self.assertEqual((status, code), (caught.exception.status, caught.exception.code))
                self.assertTrue(self.connector.ready)
                self.assertEqual(Decimal(900), self.connector.get_available_balance("USD"))

    async def test_the_status_loop_reads_the_balances_at_most_every_30_seconds_also_after_a_failure(self):
        self.patch(CryptoComExchange, "BALANCE_POLL_INTERVAL", BALANCE_POLL_INTERVAL)
        self.moment = time.monotonic()  # it stands still from here on, unless this test moves it
        self.patch(polled_exchange_base, "time", SimpleNamespace(monotonic=lambda: self.moment))

        async def reads_in(passes):
            """The time between two passes is never exactly the interval. So the sixth one comes a little too early."""
            before = len(self.stand_in.requests_for(BALANCES_PATH))
            for _ in range(passes):
                self.moment += self.connector.ORDER_POLL_INTERVAL - 0.01
                await self.one_status_pass()
            return len(self.stand_in.requests_for(BALANCES_PATH)) - before

        await self.start_until_ready()
        self.assertEqual(1, len(self.stand_in.requests_for(BALANCES_PATH)))
        self.assertEqual([0, 1, 0, 1], [await reads_in(passes) for passes in (6, 1, 6, 1)])
        self.assertFalse(self.connector.is_balance_settling)
        self.stand_in.refuse_next(BALANCES_PATH, 500, "50001")
        self.stand_in.set_balance("USD", 1000, 800)
        # The first of these two reads fails, and nobody asks again before the next one is due.
        for is_settling, available in ((True, 900), (False, 800)):
            self.assertEqual([0, 1], [await reads_in(passes) for passes in (6, 1)])
            self.assertIs(is_settling, self.connector.is_balance_settling)
            self.assertEqual(Decimal(available), self.connector.get_available_balance("USD"))
        # The same goes for whoever asks for the balances without the loop.
        await self.connector._update_balances()
        self.assertEqual(5, len(self.stand_in.requests_for(BALANCES_PATH)))

    async def test_two_reads_never_overlap_and_the_status_loop_waits_for_the_one_that_is_under_way(self):
        """Otherwise the second one could fail unseen behind the first one, or be overwritten by what the first one says."""
        await self.start_until_ready()
        request_balances, answered, may_go_on = self.connector._request_balances, [], asyncio.Event()

        async def request_balances_and_wait():
            balances = await request_balances()
            answered.append(balances)
            await may_go_on.wait()
            return balances

        self.patch(self.connector, "_request_balances", request_balances_and_wait)
        clock = self.patch(self.connector, "_time", return_value=100.0)
        for is_refused in (False, True):
            with self.subTest(is_refused=is_refused):
                previous = self.connector.balance_generation("USD")
                clock.return_value += 1
                first_start = clock.return_value
                answered.clear()
                may_go_on.clear()
                self.stand_in.set_balance("USD", 1000, 900)
                before = len(self.stand_in.requests_for(BALANCES_PATH))
                one = asyncio.ensure_future(self.connector._update_balances())
                await self.until(lambda: answered)
                self.assertEqual(previous, self.connector.balance_generation("USD"))
                clock.return_value += 1
                self.stand_in.set_balance("USD", 1000, 800)
                if is_refused:
                    self.stand_in.refuse_next(BALANCES_PATH, 500, "50001")
                passing = asyncio.ensure_future(self.one_status_pass())
                await asyncio.wait({one, passing}, timeout=0.2)  # time enough for a request that waits for nobody
                self.assertEqual(
                    (before + 1, False, False),
                    (len(self.stand_in.requests_for(BALANCES_PATH)), one.done(), passing.done()))
                may_go_on.set()
                await asyncio.gather(one, passing)
                self.assertEqual(first_start if is_refused else first_start + 1, self.connector.balance_generation("USD"))
                self.assertEqual(before + 2, len(self.stand_in.requests_for(BALANCES_PATH)))
                self.assertIs(is_refused, self.connector.is_balance_settling)
                self.assertEqual(Decimal(900 if is_refused else 800), self.connector.get_available_balance("USD"))

    async def test_the_request_is_signed_and_has_no_parameters(self):
        before = time.time()
        await self.connector._update_balances()
        self.assertLessEqual(before, self.connector.balance_generation("USD"))
        self.assertLessEqual(self.connector.balance_generation("USD"), time.time())
        request, = self.stand_in.requests
        self.assertEqual(("POST", BALANCES_PATH), (request.method, request.path))
        self.assertTrue(self.dialect.is_signed(request))
        self.assertEqual({}, json.loads(request.body)["params"])

    async def test_without_keys_nothing_is_sent(self):
        self.connector = self.new_connector([self.PAIR], crypto_com_api_key="", crypto_com_secret_key="")
        with self.assertRaises(PolledAuthError):
            await self.connector._update_balances()
        self.assertIsNone(self.connector.balance_generation("USD"))
        self.assertEqual([], self.stand_in.requests)


class TestNumberThatIsTooLarge(CryptoComExchangeTestCase):
    async def test_it_makes_an_answer_unreadable_and_nothing_of_the_answer_is_kept(self):
        """Decimal refuses such a number with an error that is no ValueError. It must not pass by the check of the answer."""
        text = f'{{"code": 1e9999999999999999999, "original": "{self.dialect.key}"}}'
        for status, expected in ((200, PolledAnswerIncompleteError), (400, PolledRefusalError)):
            with self.subTest(status=status):
                response = RESTResponse(SimpleNamespace(status=status, method="POST", text=AsyncMock(return_value=text)))
                caught = None
                try:  # assertRaises would take the traceback away
                    await web_utils.CryptoComAnswerCheck().post_process(response)
                except (PolledAnswerIncompleteError, PolledRefusalError) as error:
                    caught = error
                self.assertIs(expected, type(caught))
                self.assertIsNone(caught.__context__)
                self.assertIsNone(response._aiohttp_response)
                kept = [
                    value for frame, _ in traceback.walk_tb(caught.__traceback__)
                    if frame.f_globals["__name__"].startswith("hummingbot.")
                    for value in frame.f_locals.values() if not isinstance(value, RESTResponse)]
                self.assertNotIn(self.dialect.key, repr(kept) + str(caught))
