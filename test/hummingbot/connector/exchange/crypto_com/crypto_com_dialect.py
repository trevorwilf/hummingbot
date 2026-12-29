"""How the Exchange of Crypto.com talks, for the stand-in exchange.

From the documentation (docs/crypto_com/common_reference.md): the addresses, the type of a request and its envelope, what is
signed, the form of an answer and of an error, the codes with their HTTP status, and the 60 seconds that a nonce can be off.
From docs/crypto_com/rest_*.txt: the fields of the instruments, the books, the tickers, the balances and an order, the
parameters of an order, and the five examples below whose names begin with DOCUMENTED. Also that the answer to an order or to a
cancel only confirms the request, and that a look at the order is needed to know what became of it.

Made up: the keys, and the text of the error message, which has the key and an account in it, so that a test sees whether
somebody repeats it. That a private method has to be a POST is not written there either; it only shows a JSON body. Made up
are also all spot instruments, as the only example is a perpetual, the levels of a book below the best one, what a cursor looks
like, and an answer that lacks its list. So is all that the example of an order does not show: that a post-only order that would
take liquidity ends as REJECTED, that a spot order has the same fields as a perpetual, and that an order whose fee is not known
has no field for it. Which sign the fee of a fill has, and in which token it is, is what a test says. See the list of the
unproven points.

Made up, too, is what a cancel is answered if the order has ended (NO_ACTIVE_ORDER) or never existed (NOT_FOUND): the
documentation has these codes, but does not say when a cancel gets them. And that a cancel is carried out at once, unless a test
says otherwise, see `only_accepts_cancels_of`, and that the list of the open orders always has all of them.

Of the methods for orders the placing, the cancel, the look at one order and the list of the open orders are carried out. A test
can give the result of any method itself, see `results`.
"""

import asyncio
import hashlib
import hmac
import importlib.util
import json
import os
import re
import secrets
import sys
import tempfile
import time
from decimal import Decimal
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import (
    PlainDialect,
    PolledStandIn,
    StandInOrder,
    StandInQuote,
    StandInRequest,
)
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from unittest.mock import AsyncMock, patch

import aiohttp
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from hummingbot.client.config.client_config_map import MarketDataCollectionConfigMap
from hummingbot.client.config.trade_fee_schema_loader import TradeFeeSchemaLoader
from hummingbot.client.settings import AllConnectorSettings, ConnectorSetting, ConnectorType
from hummingbot.connector.exchange.crypto_com import (
    crypto_com_constants as CONSTANTS,
    crypto_com_web_utils as web_utils,
)
from hummingbot.connector.exchange.crypto_com.crypto_com_exchange import CryptoComExchange
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.utilities.polled_exchange import polled_constants
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder
from hummingbot.core.data_type.order_book_tracker import OrderBookTracker
from hummingbot.core.data_type.trade_fee import TradeFeeSchema
from hummingbot.core.event.event_forwarder import EventForwarder
from hummingbot.core.event.events import MarketEvent, OrderFilledEvent
from hummingbot.core.web_assistant.connections.connections_factory import ConnectionsFactory
from hummingbot.core.web_assistant.connections.data_types import RESTMethod
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory
from hummingbot.model import HummingbotBase
from hummingbot.model.market_state import MarketState

# The example of docs/crypto_com/rest_public-get-instruments.txt, and the only one: a perpetual.
DOCUMENTED_INSTRUMENT = {
    "symbol": "BTCUSD-PERP", "inst_type": "PERPETUAL_SWAP", "display_name": "BTCUSD Perpetual", "base_ccy": "BTC",
    "quote_ccy": "USD", "quote_decimals": "2", "quantity_decimals": "4", "price_tick_size": "0.5", "qty_tick_size": "0.0001",
    "max_leverage": "50", "tradable": True, "expiry_timestamp_ms": "1624012801123", "underlying_symbol": "BTCUSD-INDEX",
    "product_type": "DIGITAL_CURRENCIES"}

# The result in the example of docs/crypto_com/rest_public-get-book.txt.
DOCUMENTED_BOOK = {
    "depth": "10",
    "data": [{
        "asks": [
            ["50126.000000", "0.400000", "0"], ["50130.000000", "1.279000", "0"], ["50136.000000", "1.279000", "0"],
            ["50137.000000", "0.800000", "0"], ["50142.000000", "1.279000", "0"], ["50148.000000", "2.892900", "0"],
            ["50154.000000", "1.279000", "0"], ["50160.000000", "1.133000", "0"], ["50166.000000", "3.090700", "0"],
            ["50172.000000", "1.279000", "0"]],
        "bids": [
            ["50113.500000", "0.400000", "0"], ["50113.000000", "0.051800", "0"], ["50112.000000", "1.455300", "0"],
            ["50106.000000", "1.174800", "0"], ["50100.500000", "0.800000", "0"], ["50100.000000", "1.455300", "0"],
            ["50097.500000", "0.048000", "0"], ["50097.000000", "0.148000", "0"], ["50096.500000", "0.399200", "0"],
            ["50095.000000", "0.399200", "0"]]}],
    "instrument_name": "BTCUSD-PERP"}

# The row in the example of docs/crypto_com/rest_public-get-tickers.txt.
DOCUMENTED_TICKER = {
    "h": "51790.00", "l": "47895.50", "a": "51174.500000", "i": "BTCUSD-PERP", "v": "879.5024", "vv": "26370000.12",
    "oi": "12345.12", "c": "0.03955106", "b": "51170.000000", "k": "51180.000000", "t": "1613580710768"}

# The row in the example of docs/crypto_com/rest_private-user-balance.txt.
DOCUMENTED_BALANCE = {
    "total_available_balance": "4721.05898582", "total_margin_balance": "7595.42571782",
    "total_initial_margin": "2874.36673202", "total_position_im": "486.31273202", "total_haircut": "2388.054",
    "total_maintenance_margin": "1437.18336601", "total_position_cost": "14517.54641301",
    "total_cash_balance": "7890.00320721", "total_collateral_value": "7651.18811483",
    "total_session_unrealized_pnl": "-55.76239701", "instrument_name": "USD", "total_session_realized_pnl": "0.00000000",
    "is_liquidating": False, "total_effective_leverage": "1.90401230", "position_limit": "3000000.00000000",
    "used_position_limit": "40674.69622001", "total_isolated_cash_balance": "0.00000000", "isolated_positions": [],
    "position_balances": [
        {
            "instrument_name": "CRO", "quantity": "24422.72427884", "market_value": "4776.107959969951",
            "collateral_eligible": True, "haircut": "0.5", "collateral_amount": "2388.053979984976",
            "max_withdrawal_balance": "24422.72427884", "reserved_qty": "0.00000000"},
        {
            "instrument_name": "USD", "quantity": "3113.50747209", "market_value": "3113.50747209",
            "collateral_eligible": True, "haircut": "0", "collateral_amount": "3113.50747209",
            "max_withdrawal_balance": "3113.50747209", "reserved_qty": "0.00000000"}]}

# The result in the example of docs/crypto_com/rest_private-get-order-detail.txt, without its account id. A perpetual again.
DOCUMENTED_ORDER = {
    "order_id": "19848525", "client_oid": "1613571154900", "order_type": "LIMIT", "time_in_force": "GOOD_TILL_CANCEL",
    "side": "BUY", "exec_inst": [], "quantity": "0.0100", "limit_price": "50000.0", "order_value": "500.000000",
    "maker_fee_rate": "0.000250", "taker_fee_rate": "0.000400", "avg_price": "0.0", "cumulative_quantity": "0.0000",
    "cumulative_value": "0.000000", "cumulative_fee": "0.000000", "status": "ACTIVE", "instrument_name": "BTCUSD-PERP",
    "fee_instrument_name": "USD", "reason": "43012", "create_time": "1613575617173", "create_time_ns": "1613575617173123456",
    "update_time": "1613575617173"}


def spot_instrument(base: str, **changes) -> Dict[str, Any]:
    """
    Made up. The fields are the documented ones. That the type is CCY_PAIR for spot is not in the documentation, see C-2 in the
    list of the unproven points. A change to None leaves the field in the row, as null.
    """
    return {
        "symbol": f"{base}_USD", "inst_type": "CCY_PAIR", "display_name": f"{base}/USD", "base_ccy": base, "quote_ccy": "USD",
        "quote_decimals": 2, "quantity_decimals": 4, "price_tick_size": "0.01", "qty_tick_size": "0.0001", "max_leverage": "1",
        "tradable": True, "expiry_timestamp_ms": 0, **changes}


class CryptoComStandIn(PolledStandIn):
    """The id that this exchange gives to an order is a whole number, and its examples have it as a text."""

    def place_order(self, *args, **kwargs) -> Optional[StandInOrder]:
        order = super().place_order(*args, **kwargs)
        if order is not None:
            order.exchange_order_id = str(10 ** 17 + secrets.randbelow(9 * 10 ** 17))
        return order


class CryptoComDialect:
    """
    Make it with new_stand_in(). The key and the signature of this exchange are in the body of a request and not in its headers,
    and an error answer repeats the request. So this dialect has to see the requests that the stand-in keeps, also the ones
    that are refused before anybody looks at their signature. PolledStandIn does not pass them on.
    """

    ROOT = "/exchange/v1"
    PLACE_PATH = f"{ROOT}/private/create-order"
    CANCEL_PATH = f"{ROOT}/private/cancel-order"
    ORDER_PATH = f"{ROOT}/private/get-order-detail"
    OPEN_ORDERS_PATH = f"{ROOT}/private/get-open-orders"
    BALANCES_PATH = f"{ROOT}/private/user-balance"
    INSTRUMENTS_PATH = f"{ROOT}/public/get-instruments"
    BOOK_PATH = f"{ROOT}/public/get-book"
    TICKERS_PATH = f"{ROOT}/public/get-tickers"

    # A partly filled order stays ACTIVE. Only its cumulative_quantity tells.
    OPEN, PARTIALLY_FILLED, FILLED, CANCELED = "ACTIVE", "ACTIVE", "FILLED", "CANCELED"
    REJECTED, EXPIRED = "REJECTED", "EXPIRED"

    # HTTP status and code, as the documentation lists them.
    NOT_FOUND = (200, "40401")
    DUPLICATE_ID = (400, "204")
    INVALID_INSTRUMENT = (400, "209")
    INVALID_QUANTITY = (400, "213")
    INVALID_PRICE = (400, "308")
    NO_ACTIVE_ORDER = (500, "316")
    METHOD_NOT_FOUND = (400, "40002")
    INVALID_REQUEST = (400, "40003")
    MISSING_ARGUMENT = (400, "40004")
    INVALID_NONCE = (400, "40102")
    BAD_SIGNATURE = (401, "40101")

    SECRET_HEADERS = ()
    MAX_CLOCK_DIFFERENCE = 60
    MAX_DEPTH = 50
    WHOLE_NUMBER = re.compile(r"[0-9]{1,19}")  # an id goes up to 9,223,372,036,854,775,807

    def __init__(self):
        self.key = f"FAKE-KEY-{secrets.token_hex(8)}"
        self.secret = f"FAKE-SECRET-{secrets.token_hex(16)}"
        self.account = f"FAKE-ACCOUNT-{secrets.token_hex(4)}"
        self.results: Dict[str, Any] = {}  # by path: what a test wants as the result of a method, whatever is known here
        self.instruments: List[Dict[str, Any]] = []
        self.page_size = 1000  # how many instruments one answer has
        self.fee_token = "USD"  # of all orders
        self.sent_parameters: Dict[str, Dict[str, Any]] = {}  # by client order id: with what each order was placed
        self.only_accepts_cancels_of: Set[str] = set()  # client order ids: the answer is good, but the order stays open
        self.more_in_refusals: Dict[str, Any] = {}  # fields that a test wants in each error answer. The documentation has none
        self.requests: List[StandInRequest] = []

    @classmethod
    def new_stand_in(cls) -> CryptoComStandIn:
        stand_in = CryptoComStandIn(cls())
        stand_in.dialect.requests = stand_in.requests  # the same list: the last one is the request that is being answered
        return stand_in

    # -- The signature, written without a look at the connector ---------------------

    def signature(self, envelope: Dict[str, Any]) -> str:
        """What `sig` has to be. Raises KeyError or TypeError if the envelope lacks a part."""
        parts = [envelope["method"], envelope["id"], envelope["api_key"]]
        parameters = envelope["params"]
        for name in sorted(parameters):
            parts.append(name)
            parts.extend(parameters[name] if isinstance(parameters[name], list) else [parameters[name]])
        parts.append(envelope["nonce"])
        code = hmac.new(self.secret.encode("utf-8"), digestmod=hashlib.sha256)
        for part in parts:
            code.update(str(part).encode("utf-8"))
        return code.hexdigest()

    def is_signed(self, request: StandInRequest) -> bool:
        if self._method(request).startswith("public/"):
            return True
        envelope = self._envelope(request)
        try:
            return (envelope["method"], envelope["api_key"], envelope["sig"]) == (
                self._method(request), self.key, self.signature(envelope))
        except (KeyError, TypeError):
            return False

    def _method(self, request: StandInRequest) -> str:
        return request.path.removeprefix(f"{self.ROOT}/")

    @staticmethod
    def _envelope(request: StandInRequest) -> Dict[str, Any]:
        try:
            envelope = json.loads(request.body)
        except ValueError:
            return {}
        return envelope if isinstance(envelope, dict) else {}

    # -- Answers --------------------------------------------------------------------

    def _id_of(self, envelope: Dict[str, Any]) -> int:
        """The documentation has -1 for an id that is missing. One that cannot be read is treated the same here."""
        text = str(envelope.get("id"))
        return int(text) if self.WHOLE_NUMBER.fullmatch(text) else -1

    def refusal(self, status: int, code: str) -> Tuple[int, Dict[str, Any]]:
        """The field `original` is the request as a text, with key and signature: that is how the exchange does it."""
        request = self.requests[-1]
        envelope = self._envelope(request)
        return status, {
            "id": self._id_of(envelope),
            "method": envelope.get("method", "ERROR"),
            "code": int(code),
            "message": f"key {self.key} of account {self.account} is refused",
            "original": request.body.decode("utf-8") or request.target,
            **self.more_in_refusals,
        }

    @staticmethod
    def truncated(answer: Dict[str, Any]) -> Dict[str, Any]:
        """
        Made up: the list is missing altogether. The documentation has nothing that says how many rows there should be, so nobody
        could tell an empty list from a complete one.
        """
        return {**answer, "result": {name: value for name, value in answer["result"].items() if name != "data"}}

    def secrets(self) -> List[str]:
        """With the signature of each request that came. Empty texts are left out by the stand-in."""
        return [self.key, self.secret, self.account, *(self._envelope(request).get("sig", "") for request in self.requests)]

    def answer(self, stand_in: PolledStandIn, request: StandInRequest) -> Tuple[int, Any]:
        envelope = self._envelope(request)
        if not request.headers.get("Content-Type", "").startswith("application/json"):
            return self.refusal(*self.INVALID_REQUEST)
        if self._method(request).startswith("private/"):
            if request.method != "POST" or not self._has_texts_only(envelope):
                return self.refusal(*self.INVALID_REQUEST)
            # In whole milliseconds: with fractions of seconds the limit itself would be a matter of rounding.
            if abs(int(envelope["nonce"]) - time.time_ns() // 1_000_000) > self.MAX_CLOCK_DIFFERENCE * 1000:
                return self.refusal(*self.INVALID_NONCE)
        elif request.method != "GET":
            return self.refusal(*self.INVALID_REQUEST)
        if request.path in self.results:
            return self._success(request, self.results[request.path])
        if request.path == self.PLACE_PATH:
            return self._place(stand_in, request, envelope["params"])
        if request.path == self.CANCEL_PATH:
            return self._cancel(stand_in, request, envelope["params"])
        if request.path == self.OPEN_ORDERS_PATH:
            symbol = envelope["params"].get("instrument_name")  # without it the exchange gives those of all instruments
            return self._success(request, {
                "data": [self.order_row(order) for order in stand_in.shown_orders()
                         if not order.is_ended and symbol in (None, order.pair)]})
        if request.path == self.ORDER_PATH:
            parameters = envelope["params"]
            order = stand_in.find_order(parameters.get("client_oid") or parameters.get("order_id", ""))
            if order is None or stand_in.is_hidden(order):
                return self.refusal(*self.NOT_FOUND)
            return self._success(request, self.order_row(order))
        if request.path == self.INSTRUMENTS_PATH:
            return self._instruments(request)
        if request.path == self.BOOK_PATH:
            return self._book(stand_in, request)
        if request.path == self.TICKERS_PATH:
            return self._success(request, {
                "data": [self._ticker(symbol, quote) for symbol, quote in stand_in.quotes.items()
                         if request.parameters.get("instrument_name", symbol) == symbol]})
        if request.path == self.BALANCES_PATH and stand_in.balances:  # a test has to say first what the account has
            return self._success(request, {"data": [self._balance(stand_in)]})
        return self.refusal(*self.METHOD_NOT_FOUND)

    def _instruments(self, request: StandInRequest) -> Tuple[int, Any]:
        """A cursor is the number of the next row here. The documentation does not say what it looks like."""
        start = int(request.parameters.get("cursor", "0"))
        end = start + self.page_size
        more = {"next_cursor": str(end)} if end < len(self.instruments) else {}
        return self._success(request, {"data": self.instruments[start:end], **more})

    def _book(self, stand_in: PolledStandIn, request: StandInRequest) -> Tuple[int, Any]:
        """The best level is the quote of the stand-in. Each further one is a thousandth away from it, with one more coin."""
        symbol, depth = (request.parameters.get(name, "") for name in ("instrument_name", "depth"))
        if not symbol or not re.fullmatch(r"[0-9]{1,2}", depth) or not 1 <= int(depth) <= self.MAX_DEPTH:
            return self.refusal(*self.MISSING_ARGUMENT)
        if symbol not in stand_in.quotes:
            return self.refusal(*self.INVALID_INSTRUMENT)
        quote, steps = stand_in.quotes[symbol], [Decimal(level) / 1000 for level in range(int(depth))]
        return self._success(request, {
            "depth": depth,
            "data": [{
                "asks": [[f"{quote.ask * (1 + step):f}", str(level), "1"] for level, step in enumerate(steps, start=1)],
                "bids": [[f"{quote.bid * (1 - step):f}", str(level), "1"] for level, step in enumerate(steps, start=1)]}],
            "instrument_name": symbol})

    @staticmethod
    def _ticker(symbol: str, quote: StandInQuote) -> Dict[str, Any]:
        """Without a trade the documentation has null for the prices of trades."""
        last = None if quote.last is None else f"{quote.last:f}"
        return {
            **DOCUMENTED_TICKER, "i": symbol, "h": last, "l": last, "a": last, "c": None if last is None else "0",
            "b": f"{quote.bid:f}", "k": f"{quote.ask:f}", "t": str(time.time_ns() // 1_000_000)}

    @staticmethod
    def _balance(stand_in: PolledStandIn) -> Dict[str, Any]:
        """All that is not about these tokens is the documented example, so none of it fits to them."""
        return {**DOCUMENTED_BALANCE, "position_balances": [
            {**DOCUMENTED_BALANCE["position_balances"][0], "instrument_name": token, "quantity": f"{total:f}",
             "reserved_qty": f"{total - available:f}"}
            for token, (total, available) in stand_in.balances.items()]}

    def _has_texts_only(self, envelope: Dict[str, Any]) -> bool:
        """The documentation: all numbers must be strings."""
        numbers = [envelope["id"], envelope["nonce"]]
        if not isinstance(envelope["params"], dict) or not all(isinstance(number, str) for number in numbers):
            return False
        values = []
        for value in envelope["params"].values():
            values.extend(value if isinstance(value, list) else [value])
        return all(isinstance(value, str) for value in values) and all(map(self.WHOLE_NUMBER.fullmatch, numbers))

    def _place(self, stand_in: PolledStandIn, request: StandInRequest, parameters: Dict[str, Any]) -> Tuple[int, Any]:
        names = ("client_oid", "instrument_name", "side", "type", "price", "quantity")
        if not all(parameters.get(name) for name in names):
            return self.refusal(*self.MISSING_ARGUMENT)
        for name, error in (("price", self.INVALID_PRICE), ("quantity", self.INVALID_QUANTITY)):
            if not re.fullmatch(r"\d+(\.\d+)?", parameters[name]):
                return self.refusal(*error)
        order = stand_in.place_order(*(parameters[name] for name in names))
        if order is None:
            return self.refusal(*self.DUPLICATE_ID)
        self.sent_parameters[order.client_order_id] = parameters
        if "POST_ONLY" in parameters.get("exec_inst", []) and self._takes_liquidity(order, stand_in.quotes.get(order.pair)):
            stand_in.end_order(order.client_order_id, self.REJECTED)  # the answer to the placing does not say so
        return self._success(request, {"order_id": order.exchange_order_id, "client_oid": order.client_order_id})

    def _cancel(self, stand_in: PolledStandIn, request: StandInRequest, parameters: Dict[str, Any]) -> Tuple[int, Any]:
        order_id = parameters.get("client_oid") or parameters.get("order_id")
        if not order_id:
            return self.refusal(*self.MISSING_ARGUMENT)
        order = stand_in.find_order(order_id)
        if order is None:
            return self.refusal(*self.NOT_FOUND)
        if order.is_ended:
            return self.refusal(*self.NO_ACTIVE_ORDER)
        if order.client_order_id not in self.only_accepts_cancels_of:
            stand_in.end_order(order.client_order_id, self.CANCELED)
        return self._success(request, {"order_id": order.exchange_order_id, "client_oid": order.client_order_id})

    @staticmethod
    def _takes_liquidity(order: StandInOrder, quote: Optional[StandInQuote]) -> bool:
        if quote is None:
            return False
        return order.price >= quote.ask if order.side == "BUY" else order.price <= quote.bid

    def order_row(self, order: StandInOrder) -> Dict[str, Any]:
        """What the look at an order shows. A field that has nothing to do with this order is as in the documented example."""
        sent = self.sent_parameters.get(order.client_order_id, {})
        row = {
            **DOCUMENTED_ORDER, "account_id": self.account, "order_id": order.exchange_order_id,
            "client_oid": order.client_order_id, "order_type": order.order_type, "side": order.side,
            "time_in_force": sent.get("time_in_force", "GOOD_TILL_CANCEL"), "exec_inst": sent.get("exec_inst", []),
            "quantity": f"{order.amount:f}", "limit_price": f"{order.price:f}",
            "order_value": f"{order.amount * order.price:f}", "avg_price": PlainDialect._average_price(order) or "0.0",
            "cumulative_quantity": f"{order.filled_base:f}", "cumulative_value": f"{order.filled_quote:f}",
            "status": order.state, "instrument_name": order.pair, "fee_instrument_name": self.fee_token,
            "create_time": str(int(order.created_at * 1000)), "create_time_ns": str(int(order.created_at * 1000) * 1_000_000),
            "update_time": str(int(order.updated_at * 1000))}
        if order.filled_base:
            del row["cumulative_fee"]
            if order.fee is not None:
                row["cumulative_fee"] = f"{order.fee:f}"
        return row

    def _success(self, request: StandInRequest, result: Any) -> Tuple[int, Dict[str, Any]]:
        return 200, {
            "id": self._id_of(self._envelope(request)), "method": self._method(request), "code": 0, "result": result}


class CryptoComStandInTestCase(IsolatedAsyncioWrapperTestCase):
    """A stand-in exchange, and requests to it through the web layer that a connector has, with all that the shared base adds."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.stand_in = CryptoComDialect.new_stand_in()
        self.dialect = self.stand_in.dialect
        self.stand_in.start()
        self.addCleanup(self.stand_in.stop)
        self.patch(CONSTANTS, "REST_URL", self.stand_in.base_url + CryptoComDialect.ROOT)
        # Another test can have left its session behind, which belongs to an event loop that no longer runs.
        self.patch(ConnectionsFactory, "_instance", None)
        self.factory = self.new_factory()

    async def asyncTearDown(self):
        await self.factory.close()  # all factories of a test have the same session
        await super().asyncTearDown()

    def new_connector(self, trading_pairs: List[str], **kwargs) -> CryptoComExchange:
        keys = {"crypto_com_api_key": self.dialect.key, "crypto_com_secret_key": self.dialect.secret}
        return CryptoComExchange(**{**keys, "trading_pairs": trading_pairs, **kwargs})

    def new_factory(self, **keys) -> WebAssistantsFactory:
        """The one of a new connector, so it has budgets of its own."""
        return self.new_connector([], **keys)._web_assistants_factory

    def patch(self, target, attribute: str, *args, **kwargs):
        patcher = patch.object(target, attribute, *args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    async def ask(self, method: str, parameters: Dict[str, Any] = None, factory=None) -> Dict[str, Any]:
        """A private method with its parameters in the body, a public one with them in the query."""
        is_private = method.startswith("private/")
        assistant = await (factory or self.factory).get_rest_assistant()
        return await assistant.execute_request(
            url=(web_utils.private_rest_url if is_private else web_utils.public_rest_url)(method),
            throttler_limit_id=method,
            method=RESTMethod.POST if is_private else RESTMethod.GET,
            params=None if is_private else parameters,
            data=(parameters or {}) if is_private else None,
            is_auth_required=is_private)

    async def place(self, client_order_id: str, factory=None, **changes) -> Dict[str, Any]:
        return await self.ask(CONSTANTS.CREATE_ORDER_METHOD, {
            "client_oid": client_order_id, "instrument_name": "COIN_USD", "side": "BUY", "type": "LIMIT", "price": "100",
            "quantity": "2", **changes}, factory=factory)

    async def send_as_it_is(self, path: str, envelope: Any) -> Tuple[int, Dict[str, Any]]:
        """Not through the connector: any body, and the answer as it came."""
        url, headers = self.stand_in.base_url + path, {"Content-Type": "application/json"}
        async with aiohttp.ClientSession(headers=headers) as session:
            async with session.post(url, data=json.dumps(envelope)) as answer:
                return answer.status, await answer.json()


class CryptoComExchangeTestCase(CryptoComStandInTestCase):
    """The connector itself, and a stand-in exchange with two spot instruments and some money. All of these are made up."""

    PAIR, OTHER_PAIR = "COIN-USD", "OTHER-USD"
    SYMBOL, OTHER_SYMBOL = "COIN_USD", "OTHER_USD"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.dialect.instruments = [spot_instrument("COIN"), spot_instrument("OTHER")]
        self.stand_in.set_quote(self.SYMBOL, 100, 101, last="100.25")
        self.stand_in.set_quote(self.OTHER_SYMBOL, 5, 6, last="5.25")
        self.stand_in.set_balance("USD", 1000, 900)
        self.stand_in.set_balance("COIN", 3, 2)
        # The budgets have their own tests. Here no request waits for one.
        self.patch(CONSTANTS, "RATE_LIMITS", [
            RateLimit(limit_id=limit.limit_id, limit=1000, time_interval=1) for limit in CONSTANTS.RATE_LIMITS])
        self.patch(OrderBookTracker, "_sleep", AsyncMock())
        self.patch(CryptoComExchange, "BALANCE_POLL_INTERVAL", 0.0)  # whoever asks for the balances gets new ones
        self.now = 1_000_000.0
        self.connector = self.new_connector([self.PAIR, self.OTHER_PAIR])

    async def asyncTearDown(self):
        await self.connector.stop_network()
        await super().asyncTearDown()

    async def until(self, condition: Callable[[], Any], seconds: float = 20):
        end = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), end, "It never happened.")
            await asyncio.sleep(0.01)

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


class CryptoComOrdersTestCase(CryptoComExchangeTestCase):
    """
    The connector has its rules, prices and balances, and the real recorder saves its orders in a database in memory. The
    loops of the connector do not run: a test fills or ends an order at the stand-in, and then asks for a pass with read().
    self.events has each event about an order, in the order in which they came.

    The fees are made up. The first two are the ones that the owner has set in the bot, and the most that an order can cost is
    worked out with them. The third one stands for DEFAULT_FEES of the connector, with which the shared base estimates a fee that
    the exchange does not name. All three differ, so that a test sees which one was taken.
    """

    CONFIG_FILE = "crypto_com_test.yml"
    UTILS = "hummingbot.connector.exchange.crypto_com.crypto_com_utils"  # see set_default_fees
    MAKER_FEE, TAKER_FEE = Decimal("0.0025"), Decimal("0.01")
    DEFAULT_TAKER_FEE = Decimal("0.005")

    async def asyncSetUp(self):
        self.patch(TradeFeeSchemaLoader, "configured_schema_for_exchange", return_value=TradeFeeSchema(
            maker_percent_fee_decimal=self.MAKER_FEE, taker_percent_fee_decimal=self.TAKER_FEE))
        self.set_default_fees()  # a connector reads both when it is made, and the next line makes one
        await super().asyncSetUp()
        self.patch(MarketsRecorder, "_shared_instance", None)  # another test can have left one
        self.patch(polled_constants, "PRICE_MAX_AGE", 300.0)  # nobody polls for the prices here
        engine = create_engine("sqlite:///:memory:")
        HummingbotBase.metadata.create_all(engine)
        self.addCleanup(engine.dispose)
        self.sql = SimpleNamespace(get_new_session=lambda: Session(bind=engine))
        await self.prepare()

    def set_default_fees(self):
        """
        The settings of the bot know this exchange until the end of the test. Its own file for them comes in a later phase, so
        one is written here that has DEFAULT_FEES only. The shared base runs that file for each new connector.
        """
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = os.path.join(folder.name, "crypto_com_utils.py")
        with open(path, "w") as file:
            file.write(
                "from decimal import Decimal\n\n"
                "from hummingbot.core.data_type.trade_fee import TradeFeeSchema\n\n"
                "DEFAULT_FEES = TradeFeeSchema(\n"
                f"    maker_percent_fee_decimal=Decimal('0.001'), taker_percent_fee_decimal=Decimal('{self.DEFAULT_TAKER_FEE}'))\n")
        spec = importlib.util.spec_from_file_location(self.UTILS, path)
        utils = sys.modules[self.UTILS] = importlib.util.module_from_spec(spec)
        self.addCleanup(sys.modules.pop, self.UTILS, None)
        spec.loader.exec_module(utils)
        setting = ConnectorSetting(
            name=CONSTANTS.EXCHANGE_NAME, type=ConnectorType.Exchange, example_pair=self.PAIR, centralised=True,
            use_ethereum_wallet=False, trade_fee_schema=utils.DEFAULT_FEES, config_keys=None, is_sub_domain=False,
            parent_name=None, domain_parameter=None, use_eth_gas_lookup=False)
        patcher = patch.dict(AllConnectorSettings.get_connector_settings(), {setting.name: setting})
        patcher.start()
        self.addCleanup(patcher.stop)

    async def prepare(self):
        """What the bot does at its start, with what was saved last, if there is something."""
        self.recorder = MarketsRecorder(
            sql=self.sql, markets=[self.connector], config_file_path=self.CONFIG_FILE, strategy_name="crypto_com_test",
            market_data_collection=MarketDataCollectionConfigMap(market_data_collection_enabled=False))
        self.recorder.start()
        self.recorder.restore_market_states(self.CONFIG_FILE, self.connector)
        self.events: List[Any] = []
        self.forwarder = EventForwarder(self.events.append)  # the connector alone would not keep it
        for tag in (MarketEvent.BuyOrderCreated, MarketEvent.SellOrderCreated, MarketEvent.OrderFilled,
                    MarketEvent.BuyOrderCompleted, MarketEvent.SellOrderCompleted, MarketEvent.OrderCancelled,
                    MarketEvent.OrderFailure):
            self.connector.add_listener(tag, self.forwarder)
        self.connector._set_current_timestamp(self.now)
        await self.connector._update_trading_rules()
        await self.connector._update_quotes([self.PAIR, self.OTHER_PAIR])
        await self.connector._update_balances()

    async def restart(self):
        """As after a crash: a new connector gets what was saved last, and nothing else."""
        self.connector = self.new_connector([self.PAIR, self.OTHER_PAIR])
        await self.prepare()

    def start_order(self, trade_type: TradeType = TradeType.BUY, amount: str = "1", price: str = "99",
                    order_type: OrderType = OrderType.LIMIT, trading_pair: str = CryptoComExchangeTestCase.PAIR) -> str:
        start = self.connector.buy if trade_type is TradeType.BUY else self.connector.sell
        return start(trading_pair, Decimal(amount), order_type, Decimal(price))

    async def outcome_of(self, order_id: str) -> InFlightOrder:
        """Waits until the connector has said what became of the placing."""
        orders = self.connector._order_tracker
        await self.until(lambda: order_id in orders.all_orders and not orders.all_orders[order_id].is_pending_create)
        return orders.all_orders[order_id]

    async def place_order(self, *args, **kwargs) -> InFlightOrder:
        """See start_order."""
        return await self.outcome_of(self.start_order(*args, **kwargs))

    async def read(self) -> bool:
        """One pass over the orders. False if one of them could not be read."""
        self.connector._has_read_failed = False
        await self.connector._update_order_status()
        return not self.connector._has_read_failed

    async def cancel(self, order: InFlightOrder) -> bool:
        """The whole way that a cancel of a strategy takes. Whether it is a success."""
        order_id = await self.connector._execute_cancel(order.trading_pair, order.client_order_id)
        self.assertIn(order_id, (order.client_order_id, None))
        return order_id is not None

    def change_next_row(self, order: InFlightOrder, without: Tuple[str, ...] = (), **changes):
        """The next look at an order shows this one as it is, but without some fields or with others."""
        row = {**self.dialect.order_row(self.stand_in.orders[order.client_order_id]), **changes}
        self.stand_in.change_next_answer(
            CryptoComDialect.ORDER_PATH, result={name: value for name, value in row.items() if name not in without})

    def parameters_of(self, path: str) -> List[Dict[str, Any]]:
        """Of each request for a private method that came."""
        return [json.loads(request.body)["params"] for request in self.stand_in.requests_for(path)]

    def assert_only_these_were_sent(self, *order_ids: str):
        """
        Each of them once, by all requests since the start of the test. So a test that uses this must not clear the requests.
        """
        self.assertCountEqual(
            order_ids, [parameters["client_oid"] for parameters in self.parameters_of(CryptoComDialect.PLACE_PATH)])

    def saved_orders(self) -> Dict[str, Any]:
        with self.sql.get_new_session() as session:
            row = session.query(MarketState).one_or_none()
            return {} if row is None else row.saved_state

    @property
    def event_names(self) -> List[str]:
        return [type(event).__name__ for event in self.events]

    @property
    def fills(self) -> List[OrderFilledEvent]:
        return [event for event in self.events if isinstance(event, OrderFilledEvent)]
