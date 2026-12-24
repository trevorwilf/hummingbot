"""HB-5.2c: no error is taken for one of the clock or the nonce any more, whatever its text says.

The fork read the texts of the errors. One that mentioned the time, the clock or the nonce had the request sent a second
time at once, and held back the next order for two seconds. A timeout was an exception from that. Now a request is sent
only once in every case, because a second creation could place a second order, and no text holds back an order.

The tests have kept their names from before. Each of them goes through the request method of the connector, with an
error of the kind that it really gets.
"""
import asyncio
import json
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from bidict import bidict

from hummingbot.connector.exchange.nonkyc.nonkyc_exchange import NonkycExchange
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.data_type.common import OrderType, TradeType


def answer_with_error(status, text):
    """The error that RESTAssistant raises for an answer with this status."""
    return IOError(f"Error executing request POST https://exchange.test/api/v2/createorder. HTTP status is {status}. "
                   f"Error: {text}")


def assert_sent_once_and_without_a_pause(test_case, exchange, outcome):
    """
    Creates two orders, one after the other. Each is sent once, the clock is not measured for that, and the connector
    waits at no time.

    :param outcome: what the request for the first order ends with, an error or an answer
    """
    exchange._set_trading_pair_symbol_map(bidict({"BTC/USDT": "BTC-USDT"}))
    exchange._trading_rules["BTC-USDT"] = TradingRule(
        "BTC-USDT", min_price_increment=Decimal("0.01"), min_base_amount_increment=Decimal("0.0001"))
    exchange._set_current_timestamp(1_790_000_000.0)
    exchange._account_available_balances["USDT"] = Decimal("1000")
    exchange._update_time_synchronizer = AsyncMock()
    # A third answer is there for a request that is sent again.
    execute_request = AsyncMock(side_effect=[outcome, {"id": "EX-2", "createdAt": 1}, {"id": "EX-3", "createdAt": 1}])
    exchange._web_assistants_factory = MagicMock()
    exchange._web_assistants_factory.get_rest_assistant = AsyncMock(
        return_value=SimpleNamespace(execute_request=execute_request))

    async def create_the_orders():
        for order_id in ("c-1", "c-2"):
            await exchange._create_order(
                trade_type=TradeType.BUY, order_id=order_id, trading_pair="BTC-USDT", amount=Decimal("1"),
                order_type=OrderType.LIMIT, price=Decimal("10"))
        await asyncio.gather(*(asyncio.all_tasks() - {asyncio.current_task()}))  # the updates of the order tracker

    loop = asyncio.new_event_loop()
    try:
        with patch("asyncio.sleep", new_callable=AsyncMock) as sleep:
            loop.run_until_complete(create_the_orders())
    finally:
        loop.close()
    test_case.assertEqual(
        ["c-1", "c-2"], [call.kwargs["data"]["userProvidedId"] for call in execute_request.await_args_list])
    exchange._update_time_synchronizer.assert_not_awaited()
    sleep.assert_not_awaited()


class TestTimesyncClassifierTimeoutExclusion(unittest.TestCase):

    def _assert_no_difference(self, *errors):
        for error in errors:
            with self.subTest(error=error):
                exchange = NonkycExchange(
                    nonkyc_api_key="test",
                    nonkyc_api_secret="test",
                    trading_pairs=["BTC-USDT"],
                    trading_required=False,
                )
                assert_sent_once_and_without_a_pause(self, exchange, error)

    # ------------------------------------------------------------------------------- timeouts

    def test_timed_out_is_not_time_sync(self):
        """HB-5.2c: still so, now because no error is."""
        self._assert_no_difference(TimeoutError("Request timed out"), answer_with_error(408, "Request timed out"))

    def test_timeout_error_is_not_time_sync(self):
        """HB-5.2c: still so, now because no error is."""
        self._assert_no_difference(TimeoutError("timeout"), answer_with_error(504, "TimeoutError: timeout"))

    def test_asyncio_timeout_repr_is_not_time_sync(self):
        """HB-5.2c: still so, now because no error is."""
        self._assert_no_difference(
            asyncio.TimeoutError(), aiohttp.ServerTimeoutError("Timeout on reading data from socket"))

    def test_timeout_exclusion_wins_even_with_time_word_present(self):
        """HB-5.2c: still so, and also for a timeout that does not call itself one."""
        self._assert_no_difference(
            TimeoutError("time limit exceeded: request timed out"), TimeoutError("response time limit exceeded"))

    # --------------------------------------------- texts about the clock, the time or the nonce

    def _assert_text_makes_no_difference(self, text):
        self._assert_no_difference(
            answer_with_error(400, text), answer_with_error(401, text), answer_with_error(500, text),
            answer_with_error(400, json.dumps({"error": {"code": 10001, "message": text}})),
            aiohttp.ClientOSError(10060, text))

    def test_invalid_nonce_is_time_sync(self):
        """HB-5.2c: it is not any more. The request was sent again, and the next order waited for two seconds."""
        self._assert_text_makes_no_difference("invalid nonce")

    def test_timestamp_too_old_is_time_sync(self):
        """HB-5.2c: it is not any more. The request was sent again, and the next order waited for two seconds."""
        self._assert_text_makes_no_difference("timestamp too old")

    def test_clock_skew_is_time_sync(self):
        """HB-5.2c: it is not any more. The request was sent again, and the next order waited for two seconds."""
        self._assert_text_makes_no_difference("clock skew detected")

    def test_server_time_mismatch_is_time_sync(self):
        """HB-5.2c: it is not any more. The request was sent again, and the next order waited for two seconds."""
        self._assert_text_makes_no_difference("server time mismatch")

    # -------------------------------------------------------------------------- all other texts

    def test_bare_time_substring_inside_other_words_is_not_time_sync(self):
        """HB-5.2c: still so, now because no error is."""
        self._assert_text_makes_no_difference("uptime check failed")
        self._assert_text_makes_no_difference("realtime feed disconnected")

    def test_generic_errors_are_not_time_sync(self):
        """HB-5.2c: still so, now because no error is."""
        self._assert_text_makes_no_difference("Unauthorized: invalid API key")
        self._assert_text_makes_no_difference("Insufficient funds")


if __name__ == "__main__":
    unittest.main()
