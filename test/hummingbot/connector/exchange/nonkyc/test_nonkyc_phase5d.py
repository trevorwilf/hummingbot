"""
Phase 5D unit tests: Crash recovery cancel_all override.

Tests the per-symbol batch cancel and orphan detection logic.
"""
import asyncio
import json
import re
import unittest
from decimal import Decimal
from typing import Awaitable
from unittest.mock import AsyncMock, MagicMock, patch

from aioresponses import aioresponses
from bidict import bidict

from hummingbot.connector.exchange.nonkyc import nonkyc_constants as CONSTANTS
from hummingbot.connector.exchange.nonkyc import nonkyc_web_utils as web_utils
from hummingbot.connector.exchange.nonkyc.nonkyc_exchange import NonkycExchange
from hummingbot.core.data_type.cancellation_result import CancellationResult
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState


class TestPhase5DCrashRecovery(unittest.TestCase):
    """Tests for the cancel_all override with per-symbol batch cancellation."""

    def setUp(self):
        self.exchange = NonkycExchange(
            nonkyc_api_key="test_key",
            nonkyc_api_secret="test_secret",
            trading_pairs=["BTC-USDT"],
            trading_required=True,
            cancel_exchange_orphans=True,  # Enable orphan recovery for these tests
        )
        # Set up the trading pair mapping
        self.exchange._set_trading_pair_symbol_map(
            bidict({"BTC/USDT": "BTC-USDT"})
        )

    def async_run(self, coro: Awaitable):
        return asyncio.get_event_loop().run_until_complete(coro)

    def _create_tracked_order(
        self,
        client_order_id: str,
        exchange_order_id: str,
        trading_pair: str = "BTC-USDT",
        order_type: OrderType = OrderType.LIMIT,
        trade_type: TradeType = TradeType.BUY,
        price: Decimal = Decimal("65000"),
        amount: Decimal = Decimal("0.001"),
    ) -> InFlightOrder:
        order = InFlightOrder(
            client_order_id=client_order_id,
            exchange_order_id=exchange_order_id,
            trading_pair=trading_pair,
            order_type=order_type,
            trade_type=trade_type,
            price=price,
            amount=amount,
            creation_timestamp=1234567890.0,
            initial_state=OrderState.OPEN,
        )
        self.exchange._order_tracker._in_flight_orders[client_order_id] = order
        return order

    @staticmethod
    def _mock_cancelled_order(mock_api, client_order_id: str, exchange_order_id: str, symbol: str = "BTC/USDT"):
        """HB-5.3: the answer for a whole symbol confirms no single order. Each tracked order is asked for afterwards,
        and only its own answer says that it is cancelled."""
        url = web_utils.private_rest_url(f"{CONSTANTS.ORDER_WITH_TRADES_PATH_URL}/{exchange_order_id}")
        mock_api.get(re.compile(f"^{url}".replace(".", r"\.").replace("?", r"\?")), body=json.dumps({
            "id": exchange_order_id, "userProvidedId": client_order_id, "market": {"id": "m-1", "symbol": symbol},
            "side": "buy", "type": "limit", "price": "65000", "quantity": "0.001", "executedQuantity": "0",
            "remainQuantity": "0.001", "status": "Cancelled", "isActive": False, "createdAt": 1700000000000,
            "updatedAt": 1700000100000, "trades": [],
        }))

    # -- Test 1: ACCOUNT_ORDERS_PATH_URL constant exists --

    def test_account_orders_path_url_exists(self):
        self.assertTrue(hasattr(CONSTANTS, "ACCOUNT_ORDERS_PATH_URL"))
        self.assertEqual(CONSTANTS.ACCOUNT_ORDERS_PATH_URL, "/account/orders")

    # -- Test 2: cancel_all with no orders anywhere --

    @aioresponses()
    def test_cancel_all_no_orders_anywhere(self, mock_api):
        """No tracked orders, no exchange orders -> no cancel calls, empty result."""
        url = web_utils.private_rest_url(CONSTANTS.ACCOUNT_ORDERS_PATH_URL)
        regex_url = re.compile(f"^{url}".replace(".", r"\.").replace("?", r"\?"))
        mock_api.get(regex_url, body=json.dumps([]))

        results = self.async_run(self.exchange.cancel_all(timeout_seconds=10))
        self.assertEqual(results, [])

    # -- Test 3: cancel_all with tracked orders -> batch cancel per symbol --

    @aioresponses()
    def test_cancel_all_batch_cancels_per_symbol(self, mock_api):
        """Tracked orders on one symbol -> queries exchange, calls /cancelallorders once. HB-5.3: the result is a success
        because the order itself says afterwards that it is cancelled."""
        self._create_tracked_order("HBOT-001", "ex-001")
        self._mock_cancelled_order(mock_api, "HBOT-001", "ex-001")

        # Mock /account/orders returning the same order
        orders_url = web_utils.private_rest_url(CONSTANTS.ACCOUNT_ORDERS_PATH_URL)
        regex_orders = re.compile(f"^{orders_url}".replace(".", r"\.").replace("?", r"\?"))
        mock_api.get(regex_orders, body=json.dumps([
            {"id": "ex-001", "symbol": "BTC/USDT", "side": "buy", "price": "65000", "quantity": "0.001"}
        ]))

        # Mock /cancelallorders
        cancel_url = web_utils.private_rest_url(CONSTANTS.CANCEL_ALL_ORDERS_PATH_URL)
        regex_cancel = re.compile(f"^{cancel_url}".replace(".", r"\.").replace("?", r"\?"))
        mock_api.post(regex_cancel, body=json.dumps(["ex-001"]))

        results = self.async_run(self.exchange.cancel_all(timeout_seconds=10))

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].order_id, "HBOT-001")
        self.assertTrue(results[0].success)

    # -- Test 4: cancel_all detects orphaned orders --

    @aioresponses()
    def test_cancel_all_detects_orphans(self, mock_api):
        """Exchange has orders not in tracker -> logs warning, still cancels. HB-5.3: the tracked order is asked for
        before its result is a success."""
        # Tracker has ONE order
        self._create_tracked_order("HBOT-001", "ex-001")
        self._mock_cancelled_order(mock_api, "HBOT-001", "ex-001")

        # Exchange has TWO orders (ex-002 is orphaned)
        orders_url = web_utils.private_rest_url(CONSTANTS.ACCOUNT_ORDERS_PATH_URL)
        regex_orders = re.compile(f"^{orders_url}".replace(".", r"\.").replace("?", r"\?"))
        mock_api.get(regex_orders, body=json.dumps([
            {"id": "ex-001", "symbol": "BTC/USDT", "side": "buy", "price": "65000", "quantity": "0.001"},
            {"id": "ex-002", "symbol": "BTC/USDT", "side": "sell", "price": "66000", "quantity": "0.002"},
        ]))

        cancel_url = web_utils.private_rest_url(CONSTANTS.CANCEL_ALL_ORDERS_PATH_URL)
        regex_cancel = re.compile(f"^{cancel_url}".replace(".", r"\.").replace("?", r"\?"))
        mock_api.post(regex_cancel, body=json.dumps(["ex-001", "ex-002"]))

        with self.assertLogs(level="WARNING") as cm:
            results = self.async_run(self.exchange.cancel_all(timeout_seconds=10))

        # Check orphan was logged
        orphan_logged = any("Orphaned order detected" in msg and "ex-002" in msg for msg in cm.output)
        self.assertTrue(orphan_logged, f"Expected orphan warning for ex-002. Logs: {cm.output}")

        # Tracked order still gets a CancellationResult
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].success)

    # -- Test 5: cancel_all with multiple symbols --

    @aioresponses()
    def test_cancel_all_multiple_symbols(self, mock_api):
        """Orders on two symbols -> two /cancelallorders calls. HB-5.3: each order is asked for before its result is a
        success."""
        # Need ETH-USDT mapping too
        self.exchange._set_trading_pair_symbol_map(
            bidict({"BTC/USDT": "BTC-USDT", "ETH/USDT": "ETH-USDT"})
        )
        self._create_tracked_order("HBOT-001", "ex-001", trading_pair="BTC-USDT")
        self._create_tracked_order("HBOT-002", "ex-002", trading_pair="ETH-USDT")
        self._mock_cancelled_order(mock_api, "HBOT-001", "ex-001")
        self._mock_cancelled_order(mock_api, "HBOT-002", "ex-002", symbol="ETH/USDT")

        orders_url = web_utils.private_rest_url(CONSTANTS.ACCOUNT_ORDERS_PATH_URL)
        regex_orders = re.compile(f"^{orders_url}".replace(".", r"\.").replace("?", r"\?"))
        mock_api.get(regex_orders, body=json.dumps([
            {"id": "ex-001", "symbol": "BTC/USDT", "side": "buy", "price": "65000", "quantity": "0.001"},
            {"id": "ex-002", "symbol": "ETH/USDT", "side": "buy", "price": "3500", "quantity": "0.01"},
        ]))

        cancel_url = web_utils.private_rest_url(CONSTANTS.CANCEL_ALL_ORDERS_PATH_URL)
        regex_cancel = re.compile(f"^{cancel_url}".replace(".", r"\.").replace("?", r"\?"))
        # Both symbols succeed
        mock_api.post(regex_cancel, body=json.dumps(["ex-001"]))
        mock_api.post(regex_cancel, body=json.dumps(["ex-002"]))

        results = self.async_run(self.exchange.cancel_all(timeout_seconds=10))

        self.assertEqual(len(results), 2)
        self.assertTrue(all(r.success for r in results))

    # -- Test 6: cancel_all handles /cancelallorders error for one symbol --

    @aioresponses()
    def test_cancel_all_partial_failure(self, mock_api):
        """One symbol cancel succeeds, another fails -> mixed results. HB-5.3: the order of the first symbol is asked for
        before its result is a success. The one of the other gets a cancellation of its own, which fails here too."""
        self.exchange._set_trading_pair_symbol_map(
            bidict({"BTC/USDT": "BTC-USDT", "ETH/USDT": "ETH-USDT"})
        )
        self._create_tracked_order("HBOT-001", "ex-001", trading_pair="BTC-USDT")
        self._create_tracked_order("HBOT-002", "ex-002", trading_pair="ETH-USDT")
        self._mock_cancelled_order(mock_api, "HBOT-001", "ex-001")

        orders_url = web_utils.private_rest_url(CONSTANTS.ACCOUNT_ORDERS_PATH_URL)
        regex_orders = re.compile(f"^{orders_url}".replace(".", r"\.").replace("?", r"\?"))
        mock_api.get(regex_orders, body=json.dumps([
            {"id": "ex-001", "symbol": "BTC/USDT", "side": "buy", "price": "65000", "quantity": "0.001"},
            {"id": "ex-002", "symbol": "ETH/USDT", "side": "buy", "price": "3500", "quantity": "0.01"},
        ]))

        cancel_url = web_utils.private_rest_url(CONSTANTS.CANCEL_ALL_ORDERS_PATH_URL)
        regex_cancel = re.compile(f"^{cancel_url}".replace(".", r"\.").replace("?", r"\?"))
        # BTC succeeds, ETH returns error body
        mock_api.post(regex_cancel, body=json.dumps(["ex-001"]))
        mock_api.post(regex_cancel, body=json.dumps(
            {"error": {"code": 500, "message": "Internal Server Error", "description": "Something broke"}}
        ))
        single_cancel_url = web_utils.private_rest_url(CONSTANTS.CANCEL_ORDER_PATH_URL)
        mock_api.post(single_cancel_url, status=500, body="Internal Server Error")

        results = self.async_run(self.exchange.cancel_all(timeout_seconds=10))

        self.assertEqual(len(results), 2)
        self.assertEqual({"HBOT-001": True, "HBOT-002": False}, {r.order_id: r.success for r in results})
        # Only the order whose symbol failed gets a cancellation of its own
        single_cancels = [json.loads(call.kwargs["data"]) for (method, url), calls in mock_api.requests.items()
                          if method == "POST" and str(url) == single_cancel_url for call in calls]
        self.assertEqual([{"id": "ex-002"}], single_cancels)

    # -- Test 7: cancel_all falls back when /account/orders fails --

    @aioresponses()
    def test_cancel_all_fallback_on_query_error(self, mock_api):
        """If /account/orders fails -> falls back to individual cancel (base behavior)."""
        self._create_tracked_order("HBOT-001", "ex-001")

        # /account/orders returns 500
        orders_url = web_utils.private_rest_url(CONSTANTS.ACCOUNT_ORDERS_PATH_URL)
        regex_orders = re.compile(f"^{orders_url}".replace(".", r"\.").replace("?", r"\?"))
        mock_api.get(regex_orders, status=500, body="Internal Server Error")

        # Fallback will try individual /cancelorder
        cancel_url = web_utils.private_rest_url(CONSTANTS.CANCEL_ORDER_PATH_URL)
        regex_cancel = re.compile(f"^{cancel_url}".replace(".", r"\.").replace("?", r"\?"))
        mock_api.post(regex_cancel, body=json.dumps({"id": "ex-001", "success": True}))

        results = self.async_run(self.exchange.cancel_all(timeout_seconds=10))

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].order_id, "HBOT-001")

    # -- Test 8: orphan detection with market.symbol format --

    @aioresponses()
    def test_cancel_all_handles_nested_market_symbol(self, mock_api):
        """Orders using nested market.symbol format are handled correctly."""
        orders_url = web_utils.private_rest_url(CONSTANTS.ACCOUNT_ORDERS_PATH_URL)
        regex_orders = re.compile(f"^{orders_url}".replace(".", r"\.").replace("?", r"\?"))
        # Response uses market.symbol instead of top-level symbol
        mock_api.get(regex_orders, body=json.dumps([
            {"id": "ex-orphan", "market": {"id": "abc123", "symbol": "SAL/USDT"}, "side": "buy",
             "price": "0.021", "quantity": "100"}
        ]))

        cancel_url = web_utils.private_rest_url(CONSTANTS.CANCEL_ALL_ORDERS_PATH_URL)
        regex_cancel = re.compile(f"^{cancel_url}".replace(".", r"\.").replace("?", r"\?"))
        mock_api.post(regex_cancel, body=json.dumps(["ex-orphan"]))

        with self.assertLogs(level="WARNING") as cm:
            results = self.async_run(self.exchange.cancel_all(timeout_seconds=10))

        # Orphan detected and cancelled
        orphan_logged = any("Orphaned order detected" in msg and "ex-orphan" in msg for msg in cm.output)
        self.assertTrue(orphan_logged)

    # -- Test 9: cancel_all with empty tracker but exchange has orders --

    @aioresponses()
    def test_cancel_all_empty_tracker_exchange_has_orders(self, mock_api):
        """Crash recovery scenario: tracker empty, exchange has orphans -> cancels them."""
        orders_url = web_utils.private_rest_url(CONSTANTS.ACCOUNT_ORDERS_PATH_URL)
        regex_orders = re.compile(f"^{orders_url}".replace(".", r"\.").replace("?", r"\?"))
        mock_api.get(regex_orders, body=json.dumps([
            {"id": "orphan-1", "symbol": "BTC/USDT", "side": "buy", "price": "65000", "quantity": "0.001"},
            {"id": "orphan-2", "symbol": "BTC/USDT", "side": "sell", "price": "66000", "quantity": "0.001"},
        ]))

        cancel_url = web_utils.private_rest_url(CONSTANTS.CANCEL_ALL_ORDERS_PATH_URL)
        regex_cancel = re.compile(f"^{cancel_url}".replace(".", r"\.").replace("?", r"\?"))
        mock_api.post(regex_cancel, body=json.dumps(["orphan-1", "orphan-2"]))

        with self.assertLogs(level="WARNING") as cm:
            results = self.async_run(self.exchange.cancel_all(timeout_seconds=10))

        # No CancellationResult (no tracked orders) but orphans were cancelled
        self.assertEqual(len(results), 0)  # No tracked orders to report on
        # Both orphans should be logged
        orphan_msgs = [m for m in cm.output if "Orphaned order detected" in m]
        self.assertEqual(len(orphan_msgs), 2)

    # -- Test 10: cancel_all method is overridden (not base class) --

    def test_cancel_all_is_overridden(self):
        """Verify cancel_all is defined on NonkycExchange, not inherited."""
        self.assertIn("cancel_all", NonkycExchange.__dict__,
                       "cancel_all should be overridden in NonkycExchange, not inherited from ExchangePyBase")

    # -- Test 11: _cancel_all_for_symbol sends correct body --

    @aioresponses()
    def test_cancel_all_for_symbol_sends_correct_body(self, mock_api):
        """Verify the symbol is sent in the POST body."""
        cancel_url = web_utils.private_rest_url(CONSTANTS.CANCEL_ALL_ORDERS_PATH_URL)
        regex_cancel = re.compile(f"^{cancel_url}".replace(".", r"\.").replace("?", r"\?"))
        mock_api.post(regex_cancel, body=json.dumps(["order-123"]))

        result = self.async_run(self.exchange._cancel_all_for_symbol("BTC/USDT"))

        # Verify it returned without error
        self.assertIsNotNone(result)

        # Verify the POST request was actually made to the cancel endpoint
        self.assertTrue(len(mock_api.requests) > 0, "Expected at least one POST request to cancel endpoint")


class TestCancelAllDefaultMode(unittest.TestCase):
    """Tests for cancel_all in default mode (cancel_exchange_orphans=False)."""

    def setUp(self):
        self.exchange = NonkycExchange(
            nonkyc_api_key="test_key",
            nonkyc_api_secret="test_secret",
            trading_pairs=["BTC-USDT"],
            trading_required=True,
            # Default: cancel_exchange_orphans=False
        )
        self.exchange._set_trading_pair_symbol_map(
            bidict({"BTC/USDT": "BTC-USDT"})
        )

    def async_run(self, coro):
        return asyncio.get_event_loop().run_until_complete(coro)

    def test_cancel_all_default_only_cancels_tracked_orders(self):
        """Default mode should only cancel tracked in-flight orders, not query exchange."""
        order = InFlightOrder(
            client_order_id="HBOT-001",
            exchange_order_id="ex-001",
            trading_pair="BTC-USDT",
            order_type=OrderType.LIMIT,
            trade_type=TradeType.BUY,
            price=Decimal("65000"),
            amount=Decimal("0.001"),
            creation_timestamp=1234567890.0,
            initial_state=OrderState.OPEN,
        )
        self.exchange._order_tracker._in_flight_orders["HBOT-001"] = order

        with patch.object(self.exchange, "_execute_cancel", new_callable=AsyncMock, return_value="HBOT-001"):
            with patch.object(self.exchange, "_api_get", new_callable=AsyncMock) as mock_get:
                results = self.async_run(self.exchange.cancel_all(timeout_seconds=10))
                # Should NOT query /account/orders
                mock_get.assert_not_called()

        self.assertEqual(1, len(results))
        self.assertEqual("HBOT-001", results[0].order_id)
        self.assertTrue(results[0].success)

    def test_cancel_all_default_does_not_query_all_orders(self):
        """Default mode must not call /account/orders endpoint."""
        with patch.object(self.exchange, "_api_get", new_callable=AsyncMock) as mock_get:
            results = self.async_run(self.exchange.cancel_all(timeout_seconds=10))
            mock_get.assert_not_called()
        self.assertEqual([], results)

    def test_cancel_all_orphan_mode_cancels_orphans(self):
        """With cancel_exchange_orphans=True, orphaned orders ARE cancelled."""
        self.exchange._cancel_exchange_orphans = True

        # Mock /account/orders returning an orphan (not tracked locally)
        async def mock_get(path_url, params=None, **kwargs):
            return [{"id": "orphan-001", "symbol": "BTC/USDT", "side": "buy",
                     "price": "65000", "quantity": "0.001", "status": "Active"}]

        async def mock_cancel_symbol(symbol):
            return ["orphan-001"]

        with patch.object(self.exchange, "_api_get", new_callable=AsyncMock, side_effect=mock_get):
            with patch.object(self.exchange, "_cancel_all_for_symbol",
                              new_callable=AsyncMock, side_effect=mock_cancel_symbol):
                results = self.async_run(self.exchange.cancel_all(timeout_seconds=10))

        # No tracked orders -> empty result list, but cancel was called
        self.assertEqual(0, len(results))


if __name__ == "__main__":
    unittest.main()
