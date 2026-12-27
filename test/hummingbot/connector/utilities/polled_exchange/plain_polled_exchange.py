"""The smallest connector on PolledExchangeBase, for tests only. It talks to the stand-in exchange in the PlainDialect.

A test points it at the stand-in by patching REST_URL. The address below leads nowhere.
"""

import asyncio
import hashlib
import hmac
import sys
import time
from decimal import Decimal
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect, PolledStandIn
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

import aiohttp
from bidict import bidict

from hummingbot.connector.constants import s_decimal_NaN
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.connector.utilities.polled_exchange import polled_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAuthError, PolledRefusalError
from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import PolledExchangeBase
from hummingbot.connector.utilities.polled_exchange.polled_order_book_data_source import (
    PolledBook,
    PolledOrderBookDataSource,
)
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderUpdate, TradeUpdate
from hummingbot.core.data_type.order_book_tracker import OrderBookTracker
from hummingbot.core.data_type.order_book_tracker_data_source import OrderBookTrackerDataSource
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TradeFeeBase
from hummingbot.core.web_assistant.auth import AuthBase
from hummingbot.core.web_assistant.connections.connections_factory import ConnectionsFactory
from hummingbot.core.web_assistant.connections.data_types import RESTRequest, WSRequest
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory

REST_URL = "https://plain-exchange.invalid"

RATE_LIMITS = [
    RateLimit(limit_id=path, limit=1000, time_interval=1) for path in (
        PlainDialect.PAIRS_PATH, PlainDialect.QUOTES_PATH, PlainDialect.BALANCES_PATH, PlainDialect.PLACE_PATH,
        PlainDialect.CANCEL_PATH, PlainDialect.ORDER_PATH, PlainDialect.OPEN_ORDERS_PATH, PlainDialect.PAST_ORDERS_PATH)]


def rest_url(path_url: str, domain: Optional[str] = None) -> str:
    return REST_URL + path_url


class PlainAuth(AuthBase):
    def __init__(self, key: str, secret: str):
        self._key = key
        self._secret = secret

    async def rest_authenticate(self, request: RESTRequest) -> RESTRequest:
        if request.params:
            # The query is signed, so it is written here and not by aiohttp.
            request.url = f"{request.url}?{urlencode(request.params)}"
            request.params = None
        sent_at = str(int(time.time()))
        signed = f"{sent_at}{request.method.value}{request.url[len(REST_URL):]}{request.data or ''}"
        request.headers = {
            **request.headers,
            "X-Plain-Key": self._key,
            "X-Plain-Time": sent_at,
            "X-Plain-Signature": hmac.new(self._secret.encode(), signed.encode(), hashlib.sha256).hexdigest(),
        }
        return request

    async def ws_authenticate(self, request: WSRequest) -> WSRequest:
        raise NotImplementedError


class PlainPolledExchange(PolledExchangeBase):
    ORDER_BOOK_IS_BEST_PRICES_ONLY = True
    ONLY_NOT_FOUND_LOSES_AN_ORDER = True
    RECOGNIZES_NOT_FOUND_ORDERS = False

    web_utils = SimpleNamespace(public_rest_url=rest_url, private_rest_url=rest_url)

    def __init__(self, key: str, secret: str, trading_pairs: List[str], trading_required: bool = True):
        self._key = key
        self._secret = secret
        self._trading_pairs = trading_pairs
        self._trading_required = trading_required
        super().__init__()

    @property
    def name(self) -> str:
        return "plain_polled"

    @property
    def authenticator(self) -> AuthBase:
        return PlainAuth(self._key, self._secret)

    @property
    def rate_limits_rules(self) -> List[RateLimit]:
        return RATE_LIMITS

    @property
    def domain(self) -> str:
        return ""

    @property
    def client_order_id_max_length(self) -> int:
        return 32

    @property
    def trading_rules_request_path(self) -> str:
        return PlainDialect.PAIRS_PATH

    @property
    def trading_pairs_request_path(self) -> str:
        return PlainDialect.PAIRS_PATH

    @property
    def check_network_request_path(self) -> str:
        return PlainDialect.PAIRS_PATH

    @property
    def trading_pairs(self) -> List[str]:
        return self._trading_pairs

    @property
    def is_cancel_request_in_exchange_synchronous(self) -> bool:
        return True

    @property
    def is_trading_required(self) -> bool:
        return self._trading_required

    def supported_order_types(self) -> List[OrderType]:
        return [OrderType.LIMIT]

    def _is_order_not_found_during_status_update_error(self, status_update_exception: Exception) -> bool:
        return False

    def _is_order_not_found_during_cancelation_error(self, cancelation_exception: Exception) -> bool:
        return False

    def _create_web_assistants_factory(self) -> WebAssistantsFactory:
        return WebAssistantsFactory(throttler=self._throttler, auth=self._auth)

    def _create_order_book_data_source(self) -> OrderBookTrackerDataSource:
        return PolledOrderBookDataSource(trading_pairs=self._trading_pairs, connector=self)

    def _initialize_trading_pair_symbols_from_exchange_info(self, exchange_info: Dict[str, Any]):
        self._set_trading_pair_symbol_map(bidict({row["pair"]: row["pair"] for row in exchange_info["pairs"]}))

    async def _format_trading_rules(self, exchange_info_dict: Dict[str, Any]) -> List[TradingRule]:
        return [
            TradingRule(
                row["pair"],
                min_order_size=Decimal(row["min_amount"]),
                min_price_increment=Decimal(row["price_step"]),
                min_base_amount_increment=Decimal(row["amount_step"]),
                min_notional_size=Decimal(row["min_value"]),
            ) for row in exchange_info_dict["pairs"]]

    async def _update_trading_fees(self):
        pass

    def _get_fee(self,
                 base_currency: str,
                 quote_currency: str,
                 order_type: OrderType,
                 order_side: TradeType,
                 amount: Decimal,
                 price: Decimal = s_decimal_NaN,
                 is_maker: Optional[bool] = None) -> TradeFeeBase:
        return AddedToCostTradeFee(percent=Decimal("0.01"))

    async def _request_quotes(self, trading_pairs: List[str]) -> Dict[str, PolledBook]:
        symbols = (await self.trading_pair_symbol_map()).inverse
        known = {symbols[trading_pair]: trading_pair for trading_pair in trading_pairs if trading_pair in symbols}
        if not known:
            return {}
        answer = await self._api_get(path_url=PlainDialect.QUOTES_PATH, params={"pairs": ",".join(known)})
        return {
            known[row["pair"]]: PolledBook(
                bids=[(Decimal(row["bid"]), CONSTANTS.BEST_PRICES_LEVEL_AMOUNT)],
                asks=[(Decimal(row["ask"]), CONSTANTS.BEST_PRICES_LEVEL_AMOUNT)],
                last_price=None if row["last"] is None else Decimal(row["last"]),
                exchange_time=row["time"],
            ) for row in answer["quotes"]}

    async def _request_balances(self) -> Dict[str, Tuple[Decimal, Decimal]]:
        try:
            answer = await self._api_get(path_url=PlainDialect.BALANCES_PATH, is_auth_required=True)
        except PolledRefusalError as error:
            if error.status == PlainDialect.BAD_SIGNATURE[0]:
                raise PolledAuthError("The exchange refused the key or the signature.") from None
            raise
        return {row["token"]: (Decimal(row["total"]), Decimal(row["available"])) for row in answer["balances"]}

    # The base class of this phase has the lifecycle only. No test of it places, looks up or cancels an order.

    async def _place_order(self, order_id: str, trading_pair: str, amount: Decimal, trade_type: TradeType,
                           order_type: OrderType, price: Decimal, **kwargs) -> Tuple[str, float]:
        raise NotImplementedError

    async def _place_cancel(self, order_id: str, tracked_order: InFlightOrder):
        raise NotImplementedError

    async def _all_trade_updates_for_order(self, order: InFlightOrder) -> List[TradeUpdate]:
        raise NotImplementedError

    async def _request_order_status(self, tracked_order: InFlightOrder) -> OrderUpdate:
        raise NotImplementedError


class PlainExchangeTestCase(IsolatedAsyncioWrapperTestCase):
    """A stand-in exchange with two pairs and some money, and a connector that talks to it."""

    PAIR = "COIN-USD"
    OTHER_PAIR = "OTHER-USD"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.stand_in = PolledStandIn(PlainDialect())
        self.stand_in.start()
        self.addCleanup(self.stand_in.stop)
        self.stand_in.set_quote(self.PAIR, 100, 101)
        self.stand_in.set_quote(self.OTHER_PAIR, 5, 6, last="5.25")
        self.stand_in.set_balance("USD", 1000, 900)
        self.stand_in.set_balance("COIN", 3, 2)
        self.patch(sys.modules[__name__], "REST_URL", self.stand_in.base_url)
        # Another test can have left its session behind, which belongs to an event loop that no longer runs.
        self.patch(ConnectionsFactory, "_instance", None)
        self.patch(OrderBookTracker, "_sleep", AsyncMock())
        self.ws_connect = self.patch(aiohttp.ClientSession, "ws_connect", side_effect=AssertionError("a WebSocket"))
        self.now = 1_000_000.0
        self.connector = self.new_connector([self.PAIR, self.OTHER_PAIR])

    async def asyncTearDown(self):
        await self.connector.stop_network()
        await self.connector._web_assistants_factory.close()
        self.ws_connect.assert_not_called()
        self.assertEqual([], [request for request in self.stand_in.requests if "Upgrade" in request.headers])
        await super().asyncTearDown()

    def new_connector(self, trading_pairs: List[str], **kwargs) -> PlainPolledExchange:
        dialect = self.stand_in.dialect
        return PlainPolledExchange(dialect.key, dialect.secret, trading_pairs, **kwargs)

    def patch(self, target, attribute: str, *args, **kwargs):
        patcher = patch.object(target, attribute, *args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    async def until(self, condition: Callable[[], Any], seconds: float = 20):
        end = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), end, "It never happened.")
            await asyncio.sleep(0.01)

    def hold_the_start(self) -> asyncio.Event:
        """The order book tracker waits for this event after each of its first books."""
        may_go_on = asyncio.Event()

        async def wait(delay):
            await may_go_on.wait()

        self.patch(OrderBookTracker, "_sleep", AsyncMock(side_effect=wait))
        return may_go_on

    async def one_status_pass(self):
        """The clock of the bot moves on by one interval, and the connector asks for everything once."""
        notifier = self.connector._poll_notifier
        self.now += self.connector.ORDER_POLL_INTERVAL
        self.connector.tick(self.now)
        await self.until(lambda: self.connector._poll_notifier is not notifier)

    async def start_until_ready(self):
        await self.connector.start_network()
        await self.one_status_pass()
        await self.until(lambda: self.connector.ready)
