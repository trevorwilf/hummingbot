import asyncio
import json
import re
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock, patch

from aioresponses import aioresponses
from aioresponses.core import RequestCall

from hummingbot.connector.exchange.nonkyc import nonkyc_constants as CONSTANTS, nonkyc_web_utils as web_utils
from hummingbot.connector.exchange.nonkyc.nonkyc_exchange import NonkycExchange
from hummingbot.connector.test_support.exchange_connector_test import AbstractExchangeConnectorTests
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.connector.utils import get_new_client_order_id
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, DeductedFromReturnsTradeFee, TokenAmount, TradeFeeBase


class NonkycExchangeTests(AbstractExchangeConnectorTests.ExchangeConnectorTests):

    @property
    def all_symbols_url(self):
        return web_utils.public_rest_url(path_url=CONSTANTS.MARKETS_INFO_PATH_URL)

    @property
    def latest_prices_url(self):
        symbol = self.exchange_symbol_for_tokens(self.base_asset, self.quote_asset)
        url = web_utils.public_rest_url(path_url=f"{CONSTANTS.TICKER_INFO_PATH_URL}/{symbol}")
        return url

    @property
    def network_status_url(self):
        return web_utils.public_rest_url(path_url=CONSTANTS.PING_PATH_URL)

    @property
    def trading_rules_url(self):
        return web_utils.public_rest_url(path_url=CONSTANTS.MARKETS_INFO_PATH_URL)

    @property
    def order_creation_url(self):
        return web_utils.private_rest_url(path_url=CONSTANTS.CREATE_ORDER_PATH_URL)

    @property
    def balance_url(self):
        return web_utils.private_rest_url(path_url=CONSTANTS.USER_BALANCES_PATH_URL)

    @property
    def all_symbols_request_mock_response(self):
        return [
            {
                "symbol": self.exchange_symbol_for_tokens(self.base_asset, self.quote_asset),
                "primaryTicker": self.base_asset,
                "primaryName": "CoinAlpha",
                "priceDecimals": 4,
                "quantityDecimals": 2,
                "isActive": True,
                "isPaused": False,
                "minimumQuantity": 2,
                "minQuote": 1,
                "isMinQuoteActive": True,
                "allowMarketOrders": True,
                "allowTriggerOrders": True,
                "bestAsk": "10001.0000",
                "bestBid": "9999.0000",
                "lastPrice": "9999.9000",
                "volume": "112345.8300",
                "id": "643bfabe4f63469320902710",
            }
        ]

    @property
    def latest_prices_request_mock_response(self):
        return {
            "ticker_id": f"{self.base_asset}_{self.quote_asset}",
            "base_currency": self.base_asset,
            "target_currency": self.quote_asset,
            "last_price": str(self.expected_latest_price),
            "bid": "9999.0000",
            "ask": "10001.0000",
            "high": "10100.0000",
            "low": "9900.0000",
            "base_volume": "112345.8300",
            "target_volume": "18969.8608",
        }

    @property
    def all_symbols_including_invalid_pair_mock_response(self) -> Tuple[str, Any]:
        response = [
            {
                "symbol": self.exchange_symbol_for_tokens(self.base_asset, self.quote_asset),
                "primaryTicker": self.base_asset,
                "primaryName": "CoinAlpha",
                "priceDecimals": 4,
                "quantityDecimals": 2,
                "isActive": True,
                "isPaused": False,
                "minimumQuantity": 2,
                "minQuote": 1,
                "isMinQuoteActive": True,
                "allowMarketOrders": True,
                "allowTriggerOrders": True,
                "bestAsk": "10001.0000",
                "bestBid": "9999.0000",
                "lastPrice": "9999.9000",
                "volume": "112345.8300",
                "id": "643bfabe4f63469320902710",
            },
            {
                "symbol": self.exchange_symbol_for_tokens("INVALID", "PAIR"),
                "primaryTicker": "INVALID",
                "primaryName": "InvalidCoin",
                "priceDecimals": 4,
                "quantityDecimals": 2,
                "isActive": False,
                "isPaused": True,
                "minimumQuantity": 1,
                "minQuote": 1,
                "isMinQuoteActive": False,
                "allowMarketOrders": False,
                "allowTriggerOrders": False,
                "bestAsk": "0",
                "bestBid": "0",
                "lastPrice": "0",
                "volume": "0",
                "id": "invalid123",
            },
        ]
        return "INVALID-PAIR", response

    @property
    def network_status_request_successful_mock_response(self):
        return {"serverTime": 1772170404982}

    @property
    def trading_rules_request_mock_response(self):
        return self.all_symbols_request_mock_response

    @property
    def trading_rules_request_erroneous_mock_response(self):
        return [
            {
                "symbol": self.exchange_symbol_for_tokens(self.base_asset, self.quote_asset),
                "primaryTicker": self.base_asset,
                "isActive": True,
            }
        ]

    @property
    def order_creation_request_successful_mock_response(self):
        return {
            "id": self.expected_exchange_order_id,
            "userProvidedId": "OID1",
            "symbol": self.exchange_symbol_for_tokens(self.base_asset, self.quote_asset),
            "side": "buy",
            "status": "New",
            "type": "limit",
            "quantity": "100",
            "price": "10000",
            "executedQuantity": "0",
            "createdAt": 1640000000000,
            "updatedAt": 1640000000000,
        }

    @property
    def balance_request_mock_response_for_base_and_quote(self):
        return [
            {"asset": self.base_asset, "available": "10.0", "held": "5.0"},
            {"asset": self.quote_asset, "available": "2000", "held": "0.00000000"},
        ]

    @property
    def balance_request_mock_response_only_base(self):
        return [
            {"asset": self.base_asset, "available": "10.0", "held": "5.0"},
        ]

    @aioresponses()
    async def test_update_balances(self, mock_api):
        """NonKYC may return HTTP-successful partial snapshots; omitted non-zero rows are retained."""
        self._configure_balance_response(
            response=self.balance_request_mock_response_for_base_and_quote,
            mock_api=mock_api,
        )
        await self.exchange._update_balances()

        # The first partial response omits a known non-zero quote balance. The connector must
        # preserve it and immediately request a confirmation snapshot rather than treating it as
        # zero. The following complete response resolves the quarantine.
        self._configure_balance_response(
            response=self.balance_request_mock_response_only_base,
            mock_api=mock_api,
        )
        self._configure_balance_response(
            response=self.balance_request_mock_response_for_base_and_quote,
            mock_api=mock_api,
        )
        with patch(
            "hummingbot.connector.exchange.nonkyc.nonkyc_exchange.asyncio.sleep",
            new=AsyncMock(),
        ):
            await self.exchange._update_balances()

        available_balances = self.exchange.available_balances
        total_balances = self.exchange.get_all_balances()
        self.assertEqual(Decimal("10"), available_balances[self.base_asset])
        self.assertEqual(Decimal("2000"), available_balances[self.quote_asset])
        self.assertEqual(Decimal("15"), total_balances[self.base_asset])
        self.assertEqual(Decimal("2000"), total_balances[self.quote_asset])
        self.assertFalse(self.exchange._balance_snapshot_incomplete)

    @property
    def balance_event_websocket_update(self):
        return {
            "jsonrpc": "2.0",
            "method": "currentBalances",
            "timestamp": 1772170422567,
            "portfolioData": {"totalUsdValue": "5.82", "totalBtcValue": "0.00008593"},
            "result": [
                {
                    "assetId": "abc123",
                    "ticker": self.base_asset,
                    "available": "10",
                    "held": "5",
                    "changePercent": 0,
                }
            ],
        }

    @property
    def expected_latest_price(self):
        return 9999.9

    @property
    def expected_supported_order_types(self):
        return [OrderType.LIMIT, OrderType.MARKET]

    @property
    def expected_trading_rule(self):
        return TradingRule(
            trading_pair=self.trading_pair,
            min_order_size=Decimal("2"),
            max_order_size=Decimal("Inf"),
            min_price_increment=Decimal("0.0001"),
            min_base_amount_increment=Decimal("0.01"),
            min_notional_size=Decimal("1"),
            supports_market_orders=True,
        )

    @property
    def expected_logged_error_for_erroneous_trading_rule(self):
        erroneous_rule = self.trading_rules_request_erroneous_mock_response[0]
        return f"Error parsing the trading pair rule {erroneous_rule}. Skipping."

    @property
    def expected_exchange_order_id(self):
        return "643bfabe4f63469320902710"

    @property
    def is_order_fill_http_update_included_in_status_update(self) -> bool:
        return True

    @property
    def is_order_fill_http_update_executed_during_websocket_order_event_processing(self) -> bool:
        return False

    @property
    def expected_partial_fill_price(self) -> Decimal:
        return Decimal("10500")

    @property
    def expected_partial_fill_amount(self) -> Decimal:
        return Decimal("0.5")

    @property
    def expected_fill_fee(self) -> TradeFeeBase:
        return AddedToCostTradeFee(
            percent_token=self.quote_asset,
            flat_fees=[TokenAmount(token=self.quote_asset, amount=Decimal("30"))],
        )

    @property
    def expected_fill_trade_id(self) -> str:
        return "69914db4b3e90040c2b8f0d8"

    def exchange_symbol_for_tokens(self, base_token: str, quote_token: str) -> str:
        return f"{base_token}/{quote_token}"

    def create_exchange_instance(self):
        return NonkycExchange(
            nonkyc_api_key="testAPIKey",
            nonkyc_api_secret="testSecret",
            trading_pairs=[self.trading_pair],
        )

    def validate_auth_credentials_present(self, request_call: RequestCall):
        request_headers = request_call.kwargs.get("headers", {})
        self.assertIn("X-API-KEY", request_headers)
        self.assertIn("X-API-NONCE", request_headers)
        self.assertIn("X-API-SIGN", request_headers)

    def validate_order_creation_request(self, order: InFlightOrder, request_call: RequestCall):
        request_data = json.loads(request_call.kwargs["data"])
        self.assertEqual(self.exchange_symbol_for_tokens(self.base_asset, self.quote_asset), request_data["symbol"])
        self.assertEqual(order.trade_type.name.lower(), request_data["side"])
        self.assertEqual(Decimal("100"), Decimal(request_data["quantity"]))
        self.assertEqual(Decimal("10000"), Decimal(request_data["price"]))
        self.assertEqual(order.client_order_id, request_data["userProvidedId"])

    def validate_order_cancelation_request(self, order: InFlightOrder, request_call: RequestCall):
        request_data = json.loads(request_call.kwargs["data"])
        self.assertEqual(order.exchange_order_id, request_data["id"])

    def validate_order_status_request(self, order: InFlightOrder, request_call: RequestCall):
        # NonKYC uses URL path for order status: /getorder/{client_order_id}
        # No additional params to validate beyond auth
        pass

    def validate_trades_request(self, order: InFlightOrder, request_call: RequestCall):
        # The authentication moves the parameters into the URL it signs, so the request call has none.
        request_params = self.trades_request_url.query
        self.assertEqual(
            self.exchange_symbol_for_tokens(self.base_asset, self.quote_asset),
            request_params.get("symbol"),
        )
        self.assertEqual("500", request_params.get("limit"))

    def _recording_trades_request(self, callback: Optional[Callable]) -> Callable:
        def record(url, **kwargs):
            self.trades_request_url = url
            return callback(url, **kwargs) if callback is not None else None

        return record

    @aioresponses()
    async def test_update_order_status_when_filled_correctly_processed_even_when_trade_fill_update_fails(self, mock_api):
        """
        HB-5.1: an order is not finished while its recorded fills are smaller than what the exchange says was executed.
        The inherited test expects the order to be completed with an amount of zero here.
        """
        self.exchange._set_current_timestamp(1640780000)
        self.exchange.start_tracking_order(
            order_id=self.client_order_id_prefix + "1",
            exchange_order_id=str(self.expected_exchange_order_id),
            trading_pair=self.trading_pair,
            order_type=OrderType.LIMIT,
            trade_type=TradeType.BUY,
            price=Decimal("10000"),
            amount=Decimal("1"),
        )
        order: InFlightOrder = self.exchange.in_flight_orders[self.client_order_id_prefix + "1"]

        # The fills are asked for before the status, and once more when the status says that some are missing.
        self.configure_erroneous_http_fill_trade_response(order=order, mock_api=mock_api)
        self.configure_erroneous_http_fill_trade_response(order=order, mock_api=mock_api)
        self.configure_completely_filled_order_status_response(order=order, mock_api=mock_api)
        await self.exchange._update_order_status()
        await asyncio.sleep(0.1)

        self.assertIn(order.client_order_id, self.exchange.in_flight_orders)
        self.assertTrue(order.is_open)
        self.assertEqual(0, len(self.order_filled_logger.event_log))
        self.assertEqual(0, len(self.buy_order_completed_logger.event_log))

        self.configure_full_fill_trade_response(order=order, mock_api=mock_api)
        self.configure_completely_filled_order_status_response(order=order, mock_api=mock_api)
        await self.exchange._update_order_status()
        await asyncio.sleep(0.1)

        self.assertNotIn(order.client_order_id, self.exchange.in_flight_orders)
        self.assertTrue(order.is_filled)
        self.assertEqual(1, len(self.order_filled_logger.event_log))
        self.assertEqual(self.expected_fill_fee, self.order_filled_logger.event_log[0].trade_fee)
        self.assertEqual(1, len(self.buy_order_completed_logger.event_log))
        buy_event = self.buy_order_completed_logger.event_log[0]
        self.assertEqual(order.client_order_id, buy_event.order_id)
        self.assertEqual(Decimal("1"), buy_event.base_asset_amount)
        self.assertEqual(Decimal("10000"), buy_event.quote_asset_amount)

    def _track_an_order(self) -> InFlightOrder:
        self.exchange._set_current_timestamp(1640780000)
        self.exchange.start_tracking_order(
            order_id=self.client_order_id_prefix + "1",
            exchange_order_id=str(self.expected_exchange_order_id),
            trading_pair=self.trading_pair,
            order_type=OrderType.LIMIT,
            trade_type=TradeType.BUY,
            price=Decimal("10000"),
            amount=Decimal("1"),
        )
        return self.exchange.in_flight_orders[self.client_order_id_prefix + "1"]

    @aioresponses()
    async def test_cancel_order_not_found_in_the_exchange(self, mock_api):
        """
        HB-5.2: the answer to a cancel does not say whether the order has filled, was cancelled or never existed. It asks
        for a status poll and no longer counts towards losing the order. The inherited test expects it to count once.
        """
        request_sent_event = asyncio.Event()
        order = self._track_an_order()
        self.exchange._poll_notifier.clear()
        self.configure_order_not_found_error_cancelation_response(
            order=order, mock_api=mock_api, callback=lambda *args, **kwargs: request_sent_event.set())

        self.exchange.cancel(trading_pair=self.trading_pair, client_order_id=order.client_order_id)
        await asyncio.wait_for(request_sent_event.wait(), timeout=1)
        await asyncio.sleep(0.1)

        self.assertFalse(order.is_done)
        self.assertFalse(order.is_failure)
        self.assertFalse(order.is_cancelled)
        self.assertIn(order.client_order_id, self.exchange._order_tracker.all_updatable_orders)
        self.assertEqual(0, self.exchange._order_tracker._order_not_found_records.get(order.client_order_id, 0))
        self.assertTrue(self.exchange._poll_notifier.is_set())

    @aioresponses()
    async def test_lost_order_removed_if_not_found_during_order_status_update(self, mock_api):
        """
        HB-5.2: one answer "Order not found" no longer removes a lost order. It is removed once neither the active orders
        nor the trades have shown it in several looks over five minutes. The inherited test expects it to be gone after
        the first answer.
        """
        order = self._track_an_order()
        for _ in range(self.exchange._order_tracker._lost_order_count_limit + 1):
            await self.exchange._order_tracker.process_order_not_found(client_order_id=order.client_order_id)
        self.assertNotIn(order.client_order_id, self.exchange.in_flight_orders)

        now = 1640780000
        self.exchange._time_synchronizer = MagicMock()
        self.exchange._time_synchronizer.time.side_effect = lambda: now
        for path_url in (CONSTANTS.ACCOUNT_ORDERS_PATH_URL, CONSTANTS.ACCOUNT_TRADES_PATH_URL):
            url = web_utils.private_rest_url(path_url=path_url)
            mock_api.get(re.compile(f"^{url}".replace(".", r"\.")), body="[]", repeat=True)

        for seconds in (0, 100, 200, 300):
            self.assertIn(order.client_order_id, self.exchange._order_tracker.lost_orders)
            now = 1640780000 + seconds
            self.configure_order_not_found_error_order_status_response(order=order, mock_api=mock_api)
            await self.exchange._update_lost_orders_status()
            await asyncio.sleep(0.1)

        self.assertTrue(order.is_done)
        self.assertTrue(order.is_failure)
        self.assertEqual(0, len(self.buy_order_completed_logger.event_log))
        self.assertNotIn(order.client_order_id, self.exchange._order_tracker.all_fillable_orders)
        self.assertFalse(self.is_logged("INFO", f"BUY order {order.client_order_id} completely filled."))

    def configure_successful_cancelation_response(
        self,
        order: InFlightOrder,
        mock_api: aioresponses,
        callback: Optional[Callable] = lambda *args, **kwargs: None,
    ) -> str:
        url = web_utils.private_rest_url(CONSTANTS.CANCEL_ORDER_PATH_URL)
        regex_url = re.compile(f"^{url}".replace(".", r"\.").replace("?", r"\?"))
        response = self._order_cancelation_request_successful_mock_response(order=order)
        mock_api.post(regex_url, body=json.dumps(response), callback=callback)
        return url

    def configure_erroneous_cancelation_response(
        self,
        order: InFlightOrder,
        mock_api: aioresponses,
        callback: Optional[Callable] = lambda *args, **kwargs: None,
    ) -> str:
        url = web_utils.private_rest_url(CONSTANTS.CANCEL_ORDER_PATH_URL)
        regex_url = re.compile(f"^{url}".replace(".", r"\.").replace("?", r"\?"))
        mock_api.post(regex_url, status=400, callback=callback)
        return url

    def configure_order_not_found_error_cancelation_response(
        self,
        order: InFlightOrder,
        mock_api: aioresponses,
        callback: Optional[Callable] = lambda *args, **kwargs: None,
    ) -> str:
        url = web_utils.private_rest_url(CONSTANTS.CANCEL_ORDER_PATH_URL)
        regex_url = re.compile(f"^{url}".replace(".", r"\.").replace("?", r"\?"))
        response = {"code": CONSTANTS.UNKNOWN_ORDER_ERROR_CODE, "msg": CONSTANTS.UNKNOWN_ORDER_MESSAGE}
        mock_api.post(regex_url, status=400, body=json.dumps(response), callback=callback)
        return url

    def configure_one_successful_one_erroneous_cancel_all_response(
        self,
        successful_order: InFlightOrder,
        erroneous_order: InFlightOrder,
        mock_api: aioresponses,
    ) -> List[str]:
        all_urls = []
        url = self.configure_successful_cancelation_response(order=successful_order, mock_api=mock_api)
        all_urls.append(url)
        url = self.configure_erroneous_cancelation_response(order=erroneous_order, mock_api=mock_api)
        all_urls.append(url)
        return all_urls

    def configure_completely_filled_order_status_response(
        self,
        order: InFlightOrder,
        mock_api: aioresponses,
        callback: Optional[Callable] = lambda *args, **kwargs: None,
    ) -> str:
        url = web_utils.private_rest_url(f"{CONSTANTS.ORDER_INFO_PATH_URL}/{order.exchange_order_id or order.client_order_id}")
        regex_url = re.compile(f"^{url}".replace(".", r"\.").replace("?", r"\?"))
        response = self._order_status_request_completely_filled_mock_response(order=order)
        mock_api.get(regex_url, body=json.dumps(response), callback=callback)
        return url

    def configure_canceled_order_status_response(
        self,
        order: InFlightOrder,
        mock_api: aioresponses,
        callback: Optional[Callable] = lambda *args, **kwargs: None,
    ) -> str:
        url = web_utils.private_rest_url(f"{CONSTANTS.ORDER_INFO_PATH_URL}/{order.exchange_order_id or order.client_order_id}")
        regex_url = re.compile(f"^{url}".replace(".", r"\.").replace("?", r"\?"))
        response = self._order_status_request_canceled_mock_response(order=order)
        mock_api.get(regex_url, body=json.dumps(response), callback=callback)
        return url

    def configure_open_order_status_response(
        self,
        order: InFlightOrder,
        mock_api: aioresponses,
        callback: Optional[Callable] = lambda *args, **kwargs: None,
    ) -> str:
        url = web_utils.private_rest_url(f"{CONSTANTS.ORDER_INFO_PATH_URL}/{order.exchange_order_id or order.client_order_id}")
        regex_url = re.compile(f"^{url}".replace(".", r"\.").replace("?", r"\?"))
        response = self._order_status_request_open_mock_response(order=order)
        mock_api.get(regex_url, body=json.dumps(response), callback=callback)
        return url

    def configure_http_error_order_status_response(
        self,
        order: InFlightOrder,
        mock_api: aioresponses,
        callback: Optional[Callable] = lambda *args, **kwargs: None,
    ) -> str:
        url = web_utils.private_rest_url(f"{CONSTANTS.ORDER_INFO_PATH_URL}/{order.exchange_order_id or order.client_order_id}")
        regex_url = re.compile(f"^{url}".replace(".", r"\.").replace("?", r"\?"))
        mock_api.get(regex_url, status=401, callback=callback)
        return url

    def configure_partially_filled_order_status_response(
        self,
        order: InFlightOrder,
        mock_api: aioresponses,
        callback: Optional[Callable] = lambda *args, **kwargs: None,
    ) -> str:
        url = web_utils.private_rest_url(f"{CONSTANTS.ORDER_INFO_PATH_URL}/{order.exchange_order_id or order.client_order_id}")
        regex_url = re.compile(f"^{url}".replace(".", r"\.").replace("?", r"\?"))
        response = self._order_status_request_partially_filled_mock_response(order=order)
        mock_api.get(regex_url, body=json.dumps(response), callback=callback)
        return url

    def configure_order_not_found_error_order_status_response(
        self,
        order: InFlightOrder,
        mock_api: aioresponses,
        callback: Optional[Callable] = lambda *args, **kwargs: None,
    ) -> List[str]:
        url = web_utils.private_rest_url(f"{CONSTANTS.ORDER_INFO_PATH_URL}/{order.exchange_order_id or order.client_order_id}")
        regex_url = re.compile(f"^{url}".replace(".", r"\.").replace("?", r"\?"))
        response = {"code": CONSTANTS.ORDER_NOT_EXIST_ERROR_CODE, "msg": CONSTANTS.ORDER_NOT_EXIST_MESSAGE}
        mock_api.get(regex_url, body=json.dumps(response), status=400, callback=callback)
        return [url]

    def configure_partial_fill_trade_response(
        self,
        order: InFlightOrder,
        mock_api: aioresponses,
        callback: Optional[Callable] = lambda *args, **kwargs: None,
    ) -> str:
        url = web_utils.private_rest_url(path_url=CONSTANTS.ACCOUNT_TRADES_PATH_URL)
        regex_url = re.compile(f"^{url}".replace(".", r"\.").replace("?", r"\?"))
        response = self._order_fills_request_partial_fill_mock_response(order=order)
        mock_api.get(regex_url, body=json.dumps(response), callback=self._recording_trades_request(callback))
        return url

    def configure_erroneous_http_fill_trade_response(
        self,
        order: InFlightOrder,
        mock_api: aioresponses,
        callback: Optional[Callable] = lambda *args, **kwargs: None,
    ) -> str:
        url = web_utils.private_rest_url(path_url=CONSTANTS.ACCOUNT_TRADES_PATH_URL)
        regex_url = re.compile(f"^{url}".replace(".", r"\.").replace("?", r"\?"))
        mock_api.get(regex_url, status=400, callback=callback)
        return url

    def configure_full_fill_trade_response(
        self,
        order: InFlightOrder,
        mock_api: aioresponses,
        callback: Optional[Callable] = None,
    ) -> str:
        url = web_utils.private_rest_url(path_url=CONSTANTS.ACCOUNT_TRADES_PATH_URL)
        regex_url = re.compile(f"^{url}".replace(".", r"\.").replace("?", r"\?"))
        response = self._order_fills_request_full_fill_mock_response(order=order)
        mock_api.get(regex_url, body=json.dumps(response), callback=self._recording_trades_request(callback))
        return url

    def order_event_for_new_order_websocket_update(self, order: InFlightOrder):
        return {
            "jsonrpc": "2.0",
            "method": "report",
            "params": {
                "id": order.exchange_order_id,
                "userProvidedId": order.client_order_id,
                "symbol": self.exchange_symbol_for_tokens(self.base_asset, self.quote_asset),
                "side": order.trade_type.name.lower(),
                "status": "New",
                "type": "limit",
                "quantity": str(order.amount),
                "price": str(order.price),
                "executedQuantity": "0",
                "reportType": "new",
                "createdAt": 1640000000000,
                "updatedAt": 1640000000000,
            },
        }

    def order_event_for_canceled_order_websocket_update(self, order: InFlightOrder):
        return {
            "jsonrpc": "2.0",
            "method": "report",
            "params": {
                "id": order.exchange_order_id,
                "userProvidedId": order.client_order_id,
                "symbol": self.exchange_symbol_for_tokens(self.base_asset, self.quote_asset),
                "side": order.trade_type.name.lower(),
                "status": "Cancelled",
                "type": "limit",
                "quantity": str(order.amount),
                "price": str(order.price),
                "executedQuantity": "0",
                "reportType": "canceled",
                "createdAt": 1640000000000,
                "updatedAt": 1640000000000,
            },
        }

    def order_event_for_full_fill_websocket_update(self, order: InFlightOrder):
        return {
            "jsonrpc": "2.0",
            "method": "report",
            "params": {
                "id": order.exchange_order_id,
                "userProvidedId": order.client_order_id,
                "symbol": self.exchange_symbol_for_tokens(self.base_asset, self.quote_asset),
                "side": order.trade_type.name.lower(),
                "status": "Filled",
                "type": "limit",
                "quantity": str(order.amount),
                "price": str(order.price),
                "executedQuantity": str(order.amount),
                "reportType": "trade",
                "tradeId": self.expected_fill_trade_id,
                "tradeQuantity": str(order.amount),
                "tradePrice": str(order.price),
                "tradeFee": str(self.expected_fill_fee.flat_fees[0].amount),
                "createdAt": 1640000000000,
                "updatedAt": 1640000000000,
            },
        }

    def trade_event_for_full_fill_websocket_update(self, order: InFlightOrder):
        return None

    def _order_cancelation_request_successful_mock_response(self, order: InFlightOrder) -> Any:
        return {
            "id": order.exchange_order_id or "dummyOrdId",
            "userProvidedId": order.client_order_id,
            "symbol": self.exchange_symbol_for_tokens(self.base_asset, self.quote_asset),
            "side": "buy",
            "status": "Cancelled",
            "type": "limit",
            "quantity": str(order.amount),
            "price": str(order.price),
            "executedQuantity": "0",
            "createdAt": 1640000000000,
            "updatedAt": 1640000000000,
        }

    def _order_status_request_completely_filled_mock_response(self, order: InFlightOrder) -> Any:
        return {
            "id": order.exchange_order_id,
            "userProvidedId": order.client_order_id,
            "symbol": self.exchange_symbol_for_tokens(self.base_asset, self.quote_asset),
            "side": order.trade_type.name.lower(),
            "status": "Filled",
            "type": "limit",
            "quantity": str(order.amount),
            "price": str(order.price),
            "executedQuantity": str(order.amount),
            "createdAt": 1640000000000,
            "updatedAt": 1640000000000,
        }

    def _order_status_request_canceled_mock_response(self, order: InFlightOrder) -> Any:
        return {
            "id": order.exchange_order_id,
            "userProvidedId": order.client_order_id,
            "symbol": self.exchange_symbol_for_tokens(self.base_asset, self.quote_asset),
            "side": order.trade_type.name.lower(),
            "status": "Cancelled",
            "type": "limit",
            "quantity": str(order.amount),
            "price": str(order.price),
            "executedQuantity": "0",
            "createdAt": 1640000000000,
            "updatedAt": 1640000000000,
        }

    def _order_status_request_open_mock_response(self, order: InFlightOrder) -> Any:
        return {
            "id": order.exchange_order_id,
            "userProvidedId": order.client_order_id,
            "symbol": self.exchange_symbol_for_tokens(self.base_asset, self.quote_asset),
            "side": order.trade_type.name.lower(),
            "status": "New",
            "type": "limit",
            "quantity": str(order.amount),
            "price": str(order.price),
            "executedQuantity": "0",
            "createdAt": 1640000000000,
            "updatedAt": 1640000000000,
        }

    def _order_status_request_partially_filled_mock_response(self, order: InFlightOrder) -> Any:
        return {
            "id": order.exchange_order_id,
            "userProvidedId": order.client_order_id,
            "symbol": self.exchange_symbol_for_tokens(self.base_asset, self.quote_asset),
            "side": order.trade_type.name.lower(),
            "status": "Partly Filled",
            "type": "limit",
            "quantity": str(order.amount),
            "price": str(order.price),
            "executedQuantity": str(self.expected_partial_fill_amount),
            "createdAt": 1640000000000,
            "updatedAt": 1640000000000,
        }

    def _order_fills_request_partial_fill_mock_response(self, order: InFlightOrder):
        return [
            {
                "id": self.expected_fill_trade_id,
                "market": {
                    "id": "66be1b9ae1d5ae4126f68be4",
                    "symbol": self.exchange_symbol_for_tokens(order.base_asset, order.quote_asset),
                },
                "orderid": order.exchange_order_id,
                "side": "Buy",
                "triggeredBy": "sell",
                "price": str(self.expected_partial_fill_price),
                "quantity": str(self.expected_partial_fill_amount),
                "fee": str(self.expected_fill_fee.flat_fees[0].amount),
                "totalWithFee": "5280.30",
                "timestamp": 1771130292620,
            }
        ]

    def _order_fills_request_full_fill_mock_response(self, order: InFlightOrder):
        return [
            {
                "id": self.expected_fill_trade_id,
                "market": {
                    "id": "66be1b9ae1d5ae4126f68be4",
                    "symbol": self.exchange_symbol_for_tokens(order.base_asset, order.quote_asset),
                },
                "orderid": order.exchange_order_id,
                "side": "Buy",
                "triggeredBy": "sell",
                "price": str(order.price),
                "quantity": str(order.amount),
                "fee": str(self.expected_fill_fee.flat_fees[0].amount),
                "totalWithFee": str(order.amount * order.price),
                "timestamp": 1771130292620,
            }
        ]
