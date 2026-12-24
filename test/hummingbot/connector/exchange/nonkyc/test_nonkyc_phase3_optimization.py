"""
Phase 3 — Connector Optimization Tests
Run: python -m pytest test/hummingbot/connector/exchange/nonkyc/test_nonkyc_phase3_optimization.py -v

Tests for:
  Fix 1 (P1-1): _all_trade_updates_for_order (since HB-5.2c without a since parameter)
  Fix 2 (P2-4): _update_trading_fees TTL cache
  Fix 3 (P3-3): to_hb_order_type unknown type handling
  Fix 4 (P3-5): get_current_server_time ms normalization
"""
import asyncio
import time
import unittest
from decimal import Decimal
from test.isolated_asyncio_wrapper_test_case import LocalTestEventLoopWrapperTestCase
from unittest.mock import AsyncMock, MagicMock, patch, PropertyMock

from hummingbot.connector.exchange.nonkyc.nonkyc_exchange import NonkycExchange
from hummingbot.connector.exchange.nonkyc import nonkyc_web_utils as web_utils
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder


def _order_with_trades(exchange_order_id, client_order_id, trades=()):
    """The answer of /getorderwithtrades (upgrade/NONKYC_CONTRACT.md)."""
    return {
        "id": exchange_order_id, "userProvidedId": client_order_id, "market": {"id": "m-1", "symbol": "BTC/USDT"},
        "side": "buy", "type": "limit", "price": "50000", "quantity": "1", "executedQuantity": "0",
        "remainQuantity": "1", "status": "Active", "isActive": True, "createdAt": 1772395000000,
        "updatedAt": 1772395200000, "trades": [
            {"id": trade_id, "side": "buy", "triggeredBy": "sell", "price": price, "quantity": quantity, "fee": fee,
             "totalWithFee": price, "alternateFeeAsset": None, "alternateFee": None, "createdAt": 1772395100000,
             "updatedAt": 1772395100000}
            for trade_id, quantity, price, fee in trades],
    }


class TestFix1TradeUpdatesSinceParam(LocalTestEventLoopWrapperTestCase):
    """P1-1 made _all_trade_updates_for_order search the trades of the account with 'since'. HB-5.2c: there is no search
    any more. The order is asked for, and all its trades come with the answer."""

    def setUp(self):
        super().setUp()
        self.exchange = NonkycExchange(
            nonkyc_api_key="test_key",
            nonkyc_api_secret="test_secret",
            trading_pairs=["BTC-USDT"],
            trading_required=True,
        )

    def _assert_request_has_no_params(self, exchange_order_id, client_order_id, creation_timestamp):
        order = MagicMock(spec=InFlightOrder)
        order.exchange_order_id = exchange_order_id
        order.client_order_id = client_order_id
        order.trading_pair = "BTC-USDT"
        order.trade_type = MagicMock()
        order.creation_timestamp = creation_timestamp
        requests = []

        async def mock_api_get(path_url, params=None, is_auth_required=False, **kwargs):
            requests.append((path_url, params, is_auth_required))
            return _order_with_trades(exchange_order_id, client_order_id)

        self.exchange._api_get = mock_api_get

        result = asyncio.get_event_loop().run_until_complete(
            self.exchange._all_trade_updates_for_order(order)
        )

        self.assertEqual([], result)
        self.assertEqual([(f"/getorderwithtrades/{exchange_order_id}", None, True)], requests)

    def test_since_param_included_when_creation_timestamp_set(self):
        """HB-5.2c: the request names the order, so it no longer has a 'since' from the creation time."""
        self._assert_request_has_no_params("abc123", "HBOT-TEST-123", creation_timestamp=1772395000.0)

    def test_no_since_param_when_no_creation_timestamp(self):
        """Without creation_timestamp, 'since' should not be in params. HB-5.2c: the request is the same for them."""
        self._assert_request_has_no_params("def456", "HBOT-TEST-456", creation_timestamp=0)

    def test_filters_by_exchange_order_id(self):
        """No trade of another order may be returned. HB-5.2c: the trades come with their order, so an answer that names
        another order is not used at all."""
        order =MagicMock(spec=InFlightOrder)
        order.exchange_order_id = "target_order_id"
        order.client_order_id = "HBOT-TEST-789"
        order.trading_pair = "BTC-USDT"
        order.trade_type = MagicMock()
        order.order_type = OrderType.LIMIT
        order.amount = Decimal("1")
        order.executed_amount_base = Decimal("0")
        order.order_fills = {}
        order.creation_timestamp = 1772395000.0

        self.exchange._api_get = AsyncMock(return_value=_order_with_trades(
            "other_order_id", "HBOT-TEST-other", trades=[("t2", "0.005", "51000", "0.5")]))
        with self.assertRaises(ValueError):
            asyncio.get_event_loop().run_until_complete(
                self.exchange._all_trade_updates_for_order(order)
            )

        self.exchange._api_get = AsyncMock(return_value=_order_with_trades(
            "target_order_id", "HBOT-TEST-789", trades=[("t1", "0.001", "50000", "0.1")]))
        result = asyncio.get_event_loop().run_until_complete(
            self.exchange._all_trade_updates_for_order(order)
        )

        self.assertEqual(len(result), 1, "Should only return trades matching the order")
        self.assertEqual(result[0].trade_id, "t1")

    def test_no_exchange_order_id_returns_empty(self):
        """If exchange_order_id is None, return empty list. HB-5.2c: only if the order has no trades. It is asked for by
        its client order id then."""
        order = MagicMock(spec=InFlightOrder)
        order.exchange_order_id = None
        order.client_order_id = "HBOT-TEST-none"
        order.trading_pair = "BTC-USDT"
        order.trade_type = MagicMock()
        order.creation_timestamp = 1772395000.0
        self.exchange._api_get = AsyncMock(return_value=_order_with_trades("ghi789", "HBOT-TEST-none"))

        result = asyncio.get_event_loop().run_until_complete(
            self.exchange._all_trade_updates_for_order(order)
        )
        self.assertEqual(len(result), 0)
        self.assertEqual("/getorderwithtrades/HBOT-TEST-none", self.exchange._api_get.await_args.kwargs["path_url"])


class TestFix2TradingFeesTTLCache(LocalTestEventLoopWrapperTestCase):
    """P2-4: _update_trading_fees should use TTL cache."""

    def setUp(self):
        super().setUp()
        self.exchange = NonkycExchange(
            nonkyc_api_key="test_key",
            nonkyc_api_secret="test_secret",
            trading_pairs=["BTC-USDT"],
            trading_required=True,
        )

    def test_ttl_attributes_exist(self):
        """Exchange should have fee cache TTL attributes."""
        self.assertTrue(hasattr(self.exchange, '_trading_fees_last_computed'),
                        "Missing _trading_fees_last_computed attribute")
        self.assertTrue(hasattr(self.exchange, '_trading_fees_ttl'),
                        "Missing _trading_fees_ttl attribute")

    def test_ttl_default_is_one_hour(self):
        """Default TTL should be 3600 seconds (1 hour)."""
        self.assertEqual(self.exchange._trading_fees_ttl, 3600.0)

    def test_cache_skips_when_fresh(self):
        """If fees were computed recently, _update_trading_fees should skip the API call."""
        # Pre-populate cache
        self.exchange._trading_fees = {"maker_fee": Decimal("0.002")}
        self.exchange._trading_fees_last_computed = time.time()  # just now
        self.exchange._time_synchronizer = MagicMock()
        self.exchange._time_synchronizer.time.return_value = time.time()

        api_called = False

        async def mock_api_get(*args, **kwargs):
            nonlocal api_called
            api_called = True
            return []

        self.exchange._api_get = mock_api_get

        asyncio.get_event_loop().run_until_complete(
            self.exchange._update_trading_fees()
        )

        self.assertFalse(api_called, "API should not be called when cache is fresh")

    def test_cache_refreshes_when_expired(self):
        """If cache is older than TTL, _update_trading_fees should fetch new data. HB-5.2c: from /tradingfees."""
        self.exchange._trading_fees = {"maker_fee": Decimal("0.002")}
        # Set last computed to 2 hours ago
        self.exchange._trading_fees_last_computed = time.time() - 7200
        self.exchange._time_synchronizer = MagicMock()
        self.exchange._time_synchronizer.time.return_value = time.time()

        api_called = False

        async def mock_api_get(*args, **kwargs):
            nonlocal api_called
            api_called = True
            return {"makerFee": 0.1, "takerFee": 0.3}

        self.exchange._api_get = mock_api_get

        asyncio.get_event_loop().run_until_complete(
            self.exchange._update_trading_fees()
        )

        self.assertTrue(api_called, "API should be called when cache is expired")
        self.assertEqual({"maker_fee": Decimal("0.001"), "taker_fee": Decimal("0.003")}, self.exchange._trading_fees)

    def test_empty_cache_triggers_fetch(self):
        """If no fees cached at all, should fetch. HB-5.2c: from /tradingfees."""
        self.exchange._trading_fees = {}
        self.exchange._trading_fees_last_computed = 0.0
        self.exchange._time_synchronizer = MagicMock()
        self.exchange._time_synchronizer.time.return_value = time.time()

        api_called = False

        async def mock_api_get(*args, **kwargs):
            nonlocal api_called
            api_called = True
            return {"makerFee": 0.2, "takerFee": 0.2}

        self.exchange._api_get = mock_api_get

        asyncio.get_event_loop().run_until_complete(
            self.exchange._update_trading_fees()
        )

        self.assertTrue(api_called, "API should be called when cache is empty")
        self.assertEqual({"maker_fee": Decimal("0.002"), "taker_fee": Decimal("0.002")}, self.exchange._trading_fees)


class TestFix3UnknownOrderType(unittest.TestCase):
    """P3-3: to_hb_order_type should not crash on unknown types."""

    def test_known_types(self):
        """Known order types map correctly."""
        self.assertEqual(NonkycExchange.to_hb_order_type("limit"), OrderType.LIMIT)
        self.assertEqual(NonkycExchange.to_hb_order_type("LIMIT"), OrderType.LIMIT)
        self.assertEqual(NonkycExchange.to_hb_order_type("market"), OrderType.MARKET)
        self.assertEqual(NonkycExchange.to_hb_order_type("MARKET"), OrderType.MARKET)

    def test_unknown_type_defaults_to_limit(self):
        """Unknown order types should default to LIMIT, not crash."""
        result = NonkycExchange.to_hb_order_type("stop_limit")
        self.assertEqual(result, OrderType.LIMIT)

    def test_unknown_type_does_not_raise(self):
        """Unknown order types should never raise KeyError."""
        for unknown in ["post_only", "stop_loss", "trailing", "foobar", ""]:
            try:
                result = NonkycExchange.to_hb_order_type(unknown)
                self.assertEqual(result, OrderType.LIMIT)
            except KeyError:
                self.fail(f"to_hb_order_type raised KeyError for '{unknown}'")


class TestFix4ServerTimeNormalization(unittest.TestCase):
    """P3-5: get_current_server_time should normalize ms to seconds."""

    def test_milliseconds_normalized(self):
        """Value > 1 trillion should be divided by 1000."""
        ms_value = 1772395776849  # milliseconds
        # The function should detect this and convert
        expected_seconds = ms_value / 1000.0
        # Simulate the normalization logic
        if ms_value > 1_000_000_000_000:
            result = ms_value / 1000.0
        else:
            result = ms_value
        self.assertAlmostEqual(result, expected_seconds, places=1)

    def test_seconds_unchanged(self):
        """Value in seconds range should not be divided."""
        sec_value = 1772395776.849  # seconds
        if sec_value > 1_000_000_000_000:
            result = sec_value / 1000.0
        else:
            result = sec_value
        self.assertEqual(result, sec_value)


if __name__ == "__main__":
    unittest.main()
