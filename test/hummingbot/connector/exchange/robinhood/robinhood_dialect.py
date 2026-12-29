"""How Robinhood talks, for the stand-in exchange, a test case with both, and one with the connector too.

From the documentation (docs/robinhood/openapi.json.txt and docs/robinhood/api_docs_page.txt): the paths with their parameters,
the fields of the answers and whether they are numbers or texts, the words for the states, the form of an error, what is signed,
and that a timestamp is good for 30 seconds.

Made up, because the documentation does not say it:
- the order of the list of orders (the newest first), the size of a page, and that a cursor is a position
- the answer to a client order id that is taken, to a cancel of an order that has ended, and to a wrong account number
- the answer to an amount outside of the limits of its pair, and that the smallest value counts for both sides
- that a client order id is taken with hyphens and small letters only: the documentation says "uuid" and no more
- that the filter for the state "open" leaves out an order that is partly filled: no filter is documented for that state. So
  the open orders lack such an order if somebody else has placed it. If the real filter gives it, they lack none
- that a timestamp may be ahead by 30 seconds too
- that an order is cancelled at once, unless a test wants its cancel to be accepted only: see only_accepts_cancels_of
- that the word for a pair that can be traded is "tradable"

Not shown, because the stand-in does not have it:
- how old a price is: the documented answer has no time either, so the age that a test sets has no effect here
- each single fill: "executions" has one row for all of them, with their average price. A test that needs them says them itself

The definition calls amounts and prices numbers, the sample program sends texts. An order is refused if one of them is no plain
text, so that a test sees which form the connector sends. With takes_numbers the numbers of JSON are taken too, and with
writes_texts the rows of orders have texts in place of their numbers.

A test can change the rows of the accounts and of the pairs. Orders and prices follow what the row of the pair says then.
"""

import asyncio
import base64
import copy
import importlib.util
import json
import math
import re
import secrets
import sys
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from importlib.abc import Loader
from importlib.machinery import ModuleSpec
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import (
    PolledStandIn,
    StandInOrder,
    StandInRequest,
)
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlencode

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from hummingbot.client.config.client_config_map import MarketDataCollectionConfigMap
from hummingbot.client.settings import AllConnectorSettings, ConnectorSetting, ConnectorType
from hummingbot.connector.exchange.robinhood import robinhood_constants as CONSTANTS, robinhood_web_utils as web_utils
from hummingbot.connector.exchange.robinhood.robinhood_exchange import RobinhoodExchange
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.utilities.polled_exchange import polled_constants as POLLED_CONSTANTS
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, TradeUpdate
from hummingbot.core.data_type.order_book_tracker import OrderBookTracker
from hummingbot.core.event.event_forwarder import EventForwarder
from hummingbot.core.event.events import MarketEvent
from hummingbot.core.web_assistant.connections.connections_factory import ConnectionsFactory
from hummingbot.core.web_assistant.connections.data_types import RESTMethod
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory
from hummingbot.model import HummingbotBase

Query = Dict[str, List[str]]


class _Invalid(Exception):
    """A request that gets HTTP 400."""

    def __init__(self, attr: str, detail: str):
        super().__init__(detail)
        self.answer = {"type": "validation_error", "errors": [{"detail": detail, "attr": attr}]}


class RobinhoodDialect:
    """It uses nothing of the connector: the paths and words below are written down a second time."""

    ACCOUNTS_PATH = "/api/v2/crypto/trading/accounts/"
    TRADING_PAIRS_PATH = "/api/v2/crypto/trading/trading_pairs/"
    HOLDINGS_PATH = "/api/v2/crypto/trading/holdings/"
    QUOTES_PATH = "/api/v2/crypto/marketdata/best_bid_ask/"
    ORDERS_PATH = "/api/v2/crypto/trading/orders/"
    CANCEL_PATH = "/api/v2/crypto/trading/orders/{id}/cancel/"

    # For each request the parameters that it needs, and those that it may have.
    QUERIES = {
        ("GET", ACCOUNTS_PATH): ((), ("cursor", "limit")),
        ("GET", TRADING_PAIRS_PATH): ((), ("symbol", "cursor", "limit")),
        ("GET", HOLDINGS_PATH): (("account_number",), ("asset_code", "cursor", "limit")),
        ("GET", QUOTES_PATH): (("symbol",), ()),
        ("GET", ORDERS_PATH): (("account_number",), (
            "cursor", "created_at_start", "created_at_end", "updated_at_start", "updated_at_end", "symbol", "side", "type",
            "state")),
        ("POST", ORDERS_PATH): (("account_number",), ()),
        ("POST", CANCEL_PATH): ((), ()),
    }
    # The words that the list of orders can be filtered by. An order can be in a state that is not among them.
    ORDER_FILTERS = {
        "side": ("buy", "sell"),
        "type": ("market", "limit", "stop_loss", "stop_limit"),
        "state": ("open", "canceled", "filled", "failed", "pending"),
    }

    PENDING, OPEN, PARTIALLY_FILLED = "pending", "open", "partially_filled"
    FILLED, CANCELED, FAILED = "filled", "canceled", "failed"
    STATES = (PENDING, OPEN, PARTIALLY_FILLED, FILLED, CANCELED, FAILED)

    BAD_SIGNATURE = (401, "client_error")
    WRONG_ACCOUNT = (403, "client_error")
    NO_SUCH_PATH = (404, "client_error")
    SECRET_HEADERS = ("x-api-key", "x-signature")

    VALID_SECONDS = 30
    # An id that is written in another way could come back in this one. Then no search for the order would find it.
    UUID_FORM = "[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}"
    PAGE_SIZE = 2
    ASSET_INCREMENT = Decimal("0.00001")
    QUOTE_INCREMENT = Decimal("0.01")
    MAX_ORDER_SIZE = Decimal("1000")  # of the asset
    MIN_ORDER_AMOUNT = Decimal("1")  # in USD
    FEE_RATIO = Decimal("0.0095")

    def __init__(self):
        seed = f"FAKE-ROBINHOOD-SEED-{secrets.token_hex(6)}".encode("ascii")  # 32 bytes
        self.key = f"rh-api-FAKE-{secrets.token_hex(8)}"
        self.private_key = base64.b64encode(seed).decode("ascii")
        self.public_key = Ed25519PrivateKey.from_private_bytes(seed).public_key()
        self.account = f"FAKE-ACCOUNT-{secrets.token_hex(4)}"
        self.pairs = ["BTC-USD", "ETH-USD", "DOGE-USD"]
        # What a test changes: one item for each account, and one for a pair, with the fields that differ from the usual ones.
        self.account_changes: List[Dict[str, Any]] = [{}]
        self.pair_changes: Dict[str, Dict[str, Any]] = {}
        self.takes_numbers = False  # in an order, besides texts
        self.writes_texts = False  # in the row of an order, in place of numbers
        self.executions: Dict[str, List[Dict[str, str]]] = {}  # each single fill of an order, by its client order id
        self.only_accepts_cancels_of: Set[str] = set()  # client order ids: the answer is good, but the order stays open

    # -- What the stand-in uses ---------------------------------------------------

    def is_signed(self, request: StandInRequest) -> bool:
        """Checks the bytes that came with the public key."""
        sent_at = request.headers.get("x-timestamp", "")
        if request.headers.get("x-api-key") != self.key or not re.fullmatch("[0-9]+", sent_at):
            return False
        if abs(time.time() - int(sent_at)) > self.VALID_SECONDS:
            return False
        signed = b"".join((
            self.key.encode("utf-8"), sent_at.encode("utf-8"), request.target.encode("utf-8"),
            request.method.encode("utf-8"), request.body))
        try:
            self.public_key.verify(base64.b64decode(request.headers.get("x-signature", ""), validate=True), signed)
        except (InvalidSignature, ValueError):
            return False
        return True

    def refusal(self, status: int, code: str) -> Tuple[int, Dict[str, Any]]:
        """The code is the documented type of the error."""
        attr = "non_field_errors" if code == "validation_error" else None
        return status, {
            "type": code, "errors": [{"detail": f"key {self.key} of account {self.account} is refused", "attr": attr}]}

    @staticmethod
    def truncated(answer: Dict[str, Any]) -> Dict[str, Any]:
        """Robinhood gives no total. So nothing in this answer tells that rows are missing."""
        return {**answer, "next": None, "results": []}

    def secrets(self) -> List[str]:
        return [self.key, self.private_key, base64.b64decode(self.private_key).decode("ascii"), self.account]

    def answer(self, stand_in: PolledStandIn, request: StandInRequest) -> Tuple[int, Any]:
        pattern = re.escape(self.CANCEL_PATH).replace(re.escape("{id}"), "([^/]+)")
        cancel = re.fullmatch(pattern, request.path)
        route = (request.method, self.CANCEL_PATH if cancel else request.path)
        if route not in self.QUERIES:
            return self.refusal(*self.NO_SUCH_PATH)
        query = parse_qs(request.query, keep_blank_values=True)
        try:
            self._check(route, request, query)
            if query.get("account_number", [self.account]) != [self.account]:
                return self.refusal(*self.WRONG_ACCOUNT)
            if cancel:
                return self._cancel(stand_in, cancel[1])
            if route == ("POST", self.ORDERS_PATH):
                return self._place(stand_in, request.body)
            if route == ("GET", self.QUOTES_PATH):
                return self._quotes(stand_in, query["symbol"])
            rows = {
                self.ACCOUNTS_PATH: self._account_rows, self.TRADING_PAIRS_PATH: self._pair_rows,
                self.HOLDINGS_PATH: self._holding_rows, self.ORDERS_PATH: self._order_rows,
            }[request.path](stand_in, query)
            return self._page(stand_in, request.path, query, rows)
        except _Invalid as error:
            return 400, error.answer

    # -- Requests -----------------------------------------------------------------

    def _check(self, route: Tuple[str, str], request: StandInRequest, query: Query):
        """What the documentation does not name is refused, so that a test sees it."""
        required, optional = self.QUERIES[route]
        for name in required:
            if name not in query:
                raise _Invalid(name, "This field is required.")
        for name in query:
            if name not in (*required, *optional):
                raise _Invalid(name, "The documentation does not name this parameter.")
        if route == ("GET", self.ORDERS_PATH):
            for name, words in self.ORDER_FILTERS.items():
                if name in query and (len(query[name]) != 1 or query[name][0] not in words):
                    raise _Invalid(name, "The documentation does not name this value.")
        if request.body and route != ("POST", self.ORDERS_PATH):
            raise _Invalid("non_field_errors", "The documentation names no body for this request.")

    def _place(self, stand_in: PolledStandIn, body: bytes) -> Tuple[int, Any]:
        try:
            order = json.loads(body)
        except ValueError:
            raise _Invalid("non_field_errors", "The body is no JSON text.") from None
        if not isinstance(order, dict):
            raise _Invalid("non_field_errors", "The body is no JSON object.")
        if order.get("type") != "limit":
            raise _Invalid("type", "The stand-in takes limit orders only.")
        self._check_fields(order, {"symbol", "client_order_id", "side", "type", "limit_order_config"}, set())
        client_order_id = order["client_order_id"]
        if not isinstance(client_order_id, str) or not re.fullmatch(self.UUID_FORM, client_order_id):
            raise _Invalid("client_order_id", "Must be a valid UUID.")
        if not self._is_tradable(order["symbol"]):
            raise _Invalid("symbol", "This pair cannot be traded.")
        pair = self._pair_row(order["symbol"])
        if order["side"] not in ("buy", "sell"):
            raise _Invalid("side", "Not a side.")
        config = order["limit_order_config"]
        if not isinstance(config, dict):
            raise _Invalid("limit_order_config", "Not an object.")
        self._check_fields(config, {"asset_quantity", "limit_price"}, {"time_in_force"})
        if config.get("time_in_force", "gtc") not in ("gtc", "gfd", "gfw", "gfm"):
            raise _Invalid("time_in_force", "Not a time in force.")
        for name, step in (("asset_quantity", pair["asset_increment"]), ("limit_price", pair["quote_increment"])):
            value = config[name]
            if self.takes_numbers and type(value) in (int, float):
                value = config[name] = f"{Decimal(str(value)):f}"
            if not isinstance(value, str) or not re.fullmatch(r"[0-9]+(\.[0-9]+)?", value):
                raise _Invalid(name, "Not a plain number as text.")
            if Decimal(value) == 0 or Decimal(value) % Decimal(step) != 0:
                raise _Invalid(name, "Zero, or not a multiple of the increment.")
        quantity, value = Decimal(config["asset_quantity"]), Decimal(config["asset_quantity"]) * Decimal(config["limit_price"])
        if quantity > Decimal(pair["max_order_size"]) or value < Decimal(pair["min_order_amount"]):
            raise _Invalid("asset_quantity", "Outside of the limits of this pair.")
        placed = stand_in.place_order(
            order["client_order_id"], order["symbol"], order["side"], order["type"], config["limit_price"],
            config["asset_quantity"])
        if placed is None:
            raise _Invalid("client_order_id", "This id is taken.")
        placed.exchange_order_id = str(uuid.uuid4())  # the documented form, the stand-in makes another one
        return 201, self._order_row(placed)

    @staticmethod
    def _check_fields(part: Dict[str, Any], required: set, optional: set):
        wrong = sorted((required - set(part)) | (set(part) - required - optional))
        if wrong:
            raise _Invalid(wrong[0], "This field is missing, or the documentation does not name it.")

    def _cancel(self, stand_in: PolledStandIn, order_id: str) -> Tuple[int, Any]:
        order = stand_in.find_order(order_id)
        if order is None or order.exchange_order_id != order_id or order.is_ended:
            raise _Invalid("id", "There is no open order with this id.")
        if order.client_order_id not in self.only_accepts_cancels_of:
            stand_in.end_order(order.client_order_id, self.CANCELED)
        return 200, self._order_row(order)

    def _quotes(self, stand_in: PolledStandIn, symbols: List[str]) -> Tuple[int, Any]:
        if not all(self._is_tradable(symbol) for symbol in symbols):
            raise _Invalid("symbol", "This pair cannot be traded.")
        quotes = [(symbol, stand_in.quotes[symbol]) for symbol in symbols if symbol in stand_in.quotes]
        return 200, {"results": [
            {"symbol": symbol, "bid": float(quote.bid), "ask": float(quote.ask)} for symbol, quote in quotes]}

    def _page(self, stand_in: PolledStandIn, path: str, query: Query, rows: List[Any]) -> Tuple[int, Any]:
        start = self._number(query, "cursor", 0)
        size = min(self._number(query, "limit", self.PAGE_SIZE), self.PAGE_SIZE)
        end = start + size

        def address(position: int) -> str:
            parameters = urlencode({**query, "cursor": [str(position)]}, doseq=True)
            return f"{stand_in.base_url}{path}?{parameters}"

        return 200, {
            "next": address(end) if end < len(rows) else None,
            "previous": address(max(0, start - size)) if start else None,
            "results": rows[start:end],
        }

    # -- Rows of a list -----------------------------------------------------------

    def _account_rows(self, stand_in: PolledStandIn, _: Query) -> List[Dict[str, Any]]:
        _, buying_power = stand_in.balances.get("USD", (Decimal(0), Decimal(0)))
        return [{
            "account_number": self.account, "status": "active", "buying_power": f"{buying_power:f}",
            "buying_power_currency": "USD", "account_type": "individual", "is_api_tradable": True,
            "fee_tier_status": {
                "fee_ratio": float(self.FEE_RATIO), "thirty_day_volume": 0.0, "next_fee_tier_ratio": 0.0075,
                "next_fee_tier_threshold": 10000.0},
            "is_subject_to_tax_withholding": False, "tax_withholding_status": "none", **changes,
        } for changes in self.account_changes]

    def _pair_rows(self, _: PolledStandIn, query: Query) -> List[Dict[str, Any]]:
        return [self._pair_row(pair) for pair in self.pairs if pair in query.get("symbol", self.pairs)]

    def _pair_row(self, pair: str) -> Dict[str, Any]:
        return {
            "symbol": pair, "asset_code": pair.split("-")[0], "quote_code": pair.split("-")[1],
            "asset_increment": f"{self.ASSET_INCREMENT:f}", "quote_increment": f"{self.QUOTE_INCREMENT:f}",
            "max_order_size": f"{self.MAX_ORDER_SIZE:f}", "min_order_amount": f"{self.MIN_ORDER_AMOUNT:f}",
            "status": "tradable", "is_api_tradable": True, **self.pair_changes.get(pair, {}),
        }

    def _is_tradable(self, symbol: Any) -> bool:
        """For orders and for prices the documentation takes USD symbols only, and only with is_api_tradable=true."""
        return symbol in self.pairs and symbol.endswith("-USD") and self._pair_row(symbol)["is_api_tradable"] is True

    def _holding_rows(self, stand_in: PolledStandIn, query: Query) -> List[Dict[str, Any]]:
        return [{
            "account_number": self.account, "asset_code": token, "total_quantity": f"{total:f}",
            "quantity_available_for_trading": f"{available:f}",
        } for token, (total, available) in stand_in.balances.items()
            if token != "USD" and token in query.get("asset_code", [token])]

    def _order_rows(self, stand_in: PolledStandIn, query: Query) -> List[Dict[str, Any]]:
        created_from, created_to = self._moment(query, "created_at_start"), self._moment(query, "created_at_end")
        updated_from, updated_to = self._moment(query, "updated_at_start"), self._moment(query, "updated_at_end")
        rows = []
        for order in reversed(stand_in.shown_orders()):
            fields = {"symbol": order.pair, "side": order.side, "type": order.order_type, "state": order.state}
            if any(query.get(name, [value]) != [value] for name, value in fields.items()):
                continue
            if created_from is not None and order.created_at < created_from:
                continue
            if created_to is not None and order.created_at > created_to:
                continue
            if updated_from is not None and order.updated_at < updated_from:
                continue
            if updated_to is not None and order.updated_at > updated_to:
                continue
            rows.append(self._order_row(order))
        return rows

    def _order_row(self, order: StandInOrder) -> Dict[str, Any]:
        average = order.filled_quote / order.filled_base if order.filled_base else None
        remaining = Decimal(0) if order.is_ended else order.amount - order.filled_base
        row = {
            "id": order.exchange_order_id, "account_number": self.account, "symbol": order.pair,
            "client_order_id": order.client_order_id, "side": order.side,
            "executions": self.executions.get(order.client_order_id, [] if average is None else [{
                "effective_price": f"{average:f}", "quantity": f"{order.filled_base:f}",
                "timestamp": self._time_text(order.updated_at)}]),
            "type": order.order_type, "state": order.state,
            "average_price": None if average is None else self._number_to_show(average),
            "filled_asset_quantity": self._number_to_show(order.filled_base),
            "created_at": self._time_text(order.created_at), "updated_at": self._time_text(order.updated_at),
            "limit_order_config": {
                "asset_quantity": self._number_to_show(order.amount), "limit_price": self._number_to_show(order.price)},
            "estimated_fee_remaining": self._number_to_show(remaining * order.price * self.FEE_RATIO),
        }
        if average is None:
            row["fee_charged"] = self._number_to_show(Decimal(0))
        elif order.fee is not None:  # otherwise it is not known, and the field is missing
            row["fee_charged"] = self._number_to_show(order.fee)
        return row

    def _number_to_show(self, number: Decimal) -> Any:
        return f"{number:f}" if self.writes_texts else float(number)

    # -- Values -------------------------------------------------------------------

    @staticmethod
    def _number(query: Query, name: str, default: int) -> int:
        text = query.get(name, [str(default)])[-1]
        if not re.fullmatch("[0-9]+", text) or (name == "limit" and int(text) == 0):
            raise _Invalid(name, "Not a number.")
        return int(text)

    @staticmethod
    def _moment(query: Query, name: str) -> Optional[float]:
        if name not in query:
            return None
        try:
            moment = datetime.fromisoformat(query[name][-1])
        except ValueError:
            raise _Invalid(name, "Not a time as in ISO 8601.") from None
        if moment.tzinfo is None:
            raise _Invalid(name, "A time without its zone.")
        return moment.timestamp()

    @staticmethod
    def _time_text(moment: float) -> str:
        return datetime.fromtimestamp(moment, tz=timezone.utc).isoformat().replace("+00:00", "Z")


class RobinhoodTestCase(IsolatedAsyncioWrapperTestCase):
    """A stand-in that talks as Robinhood, and the way of a request through the signer and the web layer of the connector."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.dialect = RobinhoodDialect()
        self.stand_in = PolledStandIn(self.dialect)
        self.stand_in.start()
        self.addCleanup(self.stand_in.stop)
        self.patch(CONSTANTS, "REST_URL", self.stand_in.base_url)
        self.forget_connections()
        self.factory = self.new_factory()
        self.addAsyncCleanup(self.factory.close)
        self.throttler, self.auth = self.factory.throttler, self.factory.auth
        # As that of another connector, which does nothing to a request but sign it, and follows a redirect.
        self.plain_factory = WebAssistantsFactory(throttler=self.throttler, auth=self.auth)
        self.addAsyncCleanup(self.plain_factory.close)

    def new_factory(self, api_key: Optional[str] = None, private_key: Optional[str] = None) -> WebAssistantsFactory:
        """
        That of a real connector, which is not started: nothing else makes one that has the keys. Without a word about them it
        gets the good ones.
        """
        connector = RobinhoodExchange(
            self.dialect.key if api_key is None else api_key,
            self.dialect.private_key if private_key is None else private_key, trading_pairs=["BTC-USD"])
        return connector._web_assistants_factory

    def forget_connections(self):
        """Another test can have left its session behind, which belongs to an event loop that no longer runs."""
        self.patch(ConnectionsFactory, "_instance", None)

    def patch(self, target, attribute: str, *args, **kwargs):
        patcher = patch.object(target, attribute, *args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    async def ask(self, path: str, data=None, method: RESTMethod = RESTMethod.GET,
                  factory: Optional[WebAssistantsFactory] = None, **kwargs) -> Any:
        """The answer to a signed request. The query stands in the path."""
        assistant = await (factory or self.factory).get_rest_assistant()
        return await assistant.execute_request(
            url=web_utils.private_rest_url(path), throttler_limit_id=CONSTANTS.ACCOUNT_POOL, method=method, data=data,
            is_auth_required=True, **kwargs)

    async def say(self, path: str, data=None, method: RESTMethod = RESTMethod.GET) -> Tuple[int, Any]:
        """HTTP status and answer as they came, errors too: what the web layer of the connector does to them is left out."""
        assistant = await self.plain_factory.get_rest_assistant()
        response = await assistant.execute_request_and_get_response(
            url=web_utils.private_rest_url(path), throttler_limit_id=CONSTANTS.ACCOUNT_POOL, method=method, data=data,
            is_auth_required=True, return_err=True)
        return response.status, await response.json()

    def orders_path(self, **parameters) -> str:
        return f"{RobinhoodDialect.ORDERS_PATH}?{urlencode({'account_number': self.dialect.account, **parameters})}"

    @staticmethod
    def order(**changes) -> Dict[str, Any]:
        return {
            "symbol": "BTC-USD", "client_order_id": str(uuid.uuid4()), "side": "buy", "type": "limit",
            "limit_order_config": {"asset_quantity": "0.5", "limit_price": "100.25", "time_in_force": "gtc"}, **changes}

    async def place(self, **changes) -> Dict[str, Any]:
        status, answer = await self.say(self.orders_path(), data=self.order(**changes), method=RESTMethod.POST)
        self.assertEqual(201, status, answer)
        return answer

    async def shown(self, **parameters) -> List[Dict[str, Any]]:
        """The rows of all pages of the list of orders."""
        rows, path = [], self.orders_path(**parameters)
        for _ in range(math.ceil(len(self.stand_in.orders) / self.dialect.PAGE_SIZE) + 1):
            status, answer = await self.say(path)
            self.assertEqual(200, status, answer)
            rows.extend(answer["results"])
            if answer["next"] is None:
                return rows
            path = answer["next"].removeprefix(self.stand_in.base_url)
        self.fail("The list has no end.")


class RobinhoodExchangeTestCase(RobinhoodTestCase):
    """
    The connector itself, and a stand-in with two prices and some money. The real limits count here too: a connector sends no
    more than 40 reads in a minute, and 15 of them for the trading pairs. A test that needs more of them would wait.

    Each status pass and each call asks for the balances here, and not only once in 30 seconds. A test about that time sets
    the interval of the connector again, which is in balance_interval.
    """

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.stand_in.set_quote("BTC-USD", 100, 101)
        self.stand_in.set_quote("ETH-USD", 5, 6)
        self.stand_in.set_balance("USD", 0, "900.5")  # Robinhood shows no total, so the first number is seen by nobody
        self.stand_in.set_balance("BTC", 3, 2)
        self.patch(OrderBookTracker, "_sleep", AsyncMock())
        self.balance_interval = RobinhoodExchange.BALANCE_POLL_INTERVAL  # the real one, wherever the connector has it from
        self.patch(RobinhoodExchange, "BALANCE_POLL_INTERVAL", 0.0)
        self.now = 1_000_000.0
        self.connector = self.new_connector()

    async def asyncTearDown(self):
        await self.connector.stop_network()
        await super().asyncTearDown()

    def new_connector(self, *trading_pairs: str, **kwargs) -> RobinhoodExchange:
        keys = {"robinhood_api_key": self.dialect.key, "robinhood_private_key": self.dialect.private_key}
        connector = RobinhoodExchange(**{**keys, **kwargs}, trading_pairs=list(trading_pairs or ("BTC-USD", "ETH-USD")))
        connector._set_current_timestamp(self.now)  # as if the clock of the bot had it: an order needs the time of its start
        return connector

    async def until(self, condition: Callable[[], Any], seconds: float = 20):
        end = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), end, "It never happened.")
            await asyncio.sleep(0.01)

    async def one_status_pass(self):
        """The clock of the bot moves on by one interval, and the connector asks for what is due."""
        notifier = self.connector._poll_notifier
        self.now += self.connector.ORDER_POLL_INTERVAL
        self.connector.tick(self.now)
        await self.until(lambda: self.connector._poll_notifier is not notifier)

    async def start_until_ready(self):
        await self.connector.start_network()
        await self.one_status_pass()
        await self.until(lambda: self.connector.ready)


class _Utils(Loader):
    """
    Makes a robinhood_utils with nothing but the DEFAULT_FEES of the connector. See enter_into_the_settings. Each run of it makes
    a new object, as that of a real file does: the settings write what the owner has set over the one that they have.
    """

    def exec_module(self, module):
        module.DEFAULT_FEES = copy.deepcopy(CONSTANTS.DEFAULT_FEES)


class RobinhoodOrdersTestCase(RobinhoodExchangeTestCase):
    """
    The connector has its rules, prices and balances, and the real recorder saves its orders in a database in memory. The loops
    of the connector do not run: a test says itself when it asks for something. self.events has every event about an order.
    The settings know the exchange here, as they will from the last phase of the connector on.

    The clock of the bot is right here, because the exchange is asked for orders by the time at which they were sent. A list has
    all its rows on one page, unless a test wants more pages.
    """

    PLACE = f"POST {RobinhoodDialect.ORDERS_PATH}"
    LIST = f"GET {RobinhoodDialect.ORDERS_PATH}"
    UNKNOWN = POLLED_CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID
    CONFIG_FILE = "robinhood.yml"
    CREATED, FILL, COMPLETED = "BuyOrderCreatedEvent", "OrderFilledEvent", "BuyOrderCompletedEvent"
    CANCELLED, FAILURE = "OrderCancelledEvent", "MarketOrderFailureEvent"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.patch(MarketsRecorder, "_shared_instance", None)  # another test can have left one
        self.patch(POLLED_CONSTANTS, "PRICE_MAX_AGE", 300.0)  # nobody polls for the prices here
        self.dialect.PAGE_SIZE = 50
        engine = create_engine("sqlite:///:memory:")
        HummingbotBase.metadata.create_all(engine)
        self.addCleanup(engine.dispose)
        self.sql = SimpleNamespace(get_new_session=lambda: Session(bind=engine))
        self.now = time.time()
        self.enter_into_the_settings()
        self.connector = self.new_connector()
        self.start_recorder()
        await self.prepare()

    def enter_into_the_settings(self):
        """
        The base class estimates a fee only by the DEFAULT_FEES of an exchange that the settings know, and reads them from its
        robinhood_utils. That file comes with the last phase of the connector. Until then this module stands in for it.
        """
        name = "hummingbot.connector.exchange.robinhood.robinhood_utils"
        utils = sys.modules[name] = importlib.util.module_from_spec(ModuleSpec(name, _Utils()))
        self.addCleanup(sys.modules.pop, name, None)
        utils.__loader__.exec_module(utils)
        setting = ConnectorSetting(
            name="robinhood", type=ConnectorType.Exchange, example_pair="BTC-USD", centralised=True, use_ethereum_wallet=False,
            trade_fee_schema=utils.DEFAULT_FEES, config_keys=None, is_sub_domain=False, parent_name=None,
            domain_parameter=None, use_eth_gas_lookup=False)
        patcher = patch.dict(AllConnectorSettings.get_connector_settings(), {"robinhood": setting})
        patcher.start()
        self.addCleanup(patcher.stop)

    def start_recorder(self):
        self.recorder = MarketsRecorder(
            sql=self.sql, markets=[self.connector], config_file_path=self.CONFIG_FILE, strategy_name="robinhood",
            market_data_collection=MarketDataCollectionConfigMap(market_data_collection_enabled=False))
        self.recorder.start()
        self.events: List[Any] = []
        self.forwarder = EventForwarder(self.events.append)  # the connector alone would not keep it
        for tag in (MarketEvent.BuyOrderCreated, MarketEvent.SellOrderCreated, MarketEvent.OrderFilled,
                    MarketEvent.BuyOrderCompleted, MarketEvent.SellOrderCompleted, MarketEvent.OrderCancelled,
                    MarketEvent.OrderFailure):
            self.connector.add_listener(tag, self.forwarder)

    async def prepare(self):
        await self.connector._update_trading_rules()
        await self.connector._update_quotes(["BTC-USD", "ETH-USD"])
        await self.connector._update_balances()

    def restore(self):
        """As after a crash: a new connector gets what was saved last, and nothing else. It has asked for nothing yet."""
        self.now = time.time()
        self.connector = self.new_connector()
        self.start_recorder()
        self.recorder.restore_market_states(self.CONFIG_FILE, self.connector)

    @property
    def event_names(self) -> List[str]:
        return [type(event).__name__ for event in self.events]

    # -- What the bot does --------------------------------------------------------

    def start_order(self, trade_type: TradeType = TradeType.BUY, amount: str = "1", price: str = "100",
                    trading_pair: str = "BTC-USD") -> str:
        start = self.connector.buy if trade_type is TradeType.BUY else self.connector.sell
        return start(trading_pair, Decimal(amount), OrderType.LIMIT, Decimal(price))

    async def outcome_of(self, order_id: str) -> InFlightOrder:
        orders = self.connector._order_tracker
        await self.until(lambda: order_id in orders.all_orders and not orders.all_orders[order_id].is_pending_create)
        return orders.all_orders[order_id]

    async def new_order(self, *args, **kwargs) -> InFlightOrder:
        """See start_order. Waits until the connector has reported what became of the order."""
        return await self.outcome_of(self.start_order(*args, **kwargs))

    async def order_of_unknown_outcome(self, *args, **kwargs) -> InFlightOrder:
        """The exchange has the order, but the connector does not know that."""
        self.stand_in.refuse_next(self.PLACE, 503, "server_error", is_carried_out=True)
        order = await self.new_order(*args, **kwargs)
        self.assertEqual(self.UNKNOWN, order.exchange_order_id)
        return order

    async def read(self) -> bool:
        """One pass over the orders. False if something could not be read or used."""
        self.connector._has_read_failed = False
        await self.connector._update_order_status()
        return not self.connector._has_read_failed

    # -- What the exchange does and says ------------------------------------------

    def fill(self, order: InFlightOrder, amount: str, price: str, fee: Optional[str] = None):
        """A little more of the order fills, and the list of its executions has a row for that. All have the same time."""
        self.stand_in.fill(order.client_order_id, amount, price, fee)
        self.dialect.executions.setdefault(order.client_order_id, []).append(
            {"effective_price": price, "quantity": amount, "timestamp": "2026-01-01T00:00:00Z"})

    def row(self, order: InFlightOrder, **changes) -> Dict[str, Any]:
        """What a list shows of the order now, with other values in these fields."""
        return {**self.dialect._order_row(self.stand_in.orders[order.client_order_id]), **changes}

    def show_next(self, *rows: Dict[str, Any]):
        """The next list of orders has these rows and no other ones."""
        self.stand_in.change_next_answer(self.LIST, results=list(rows), next=None)

    # -- What a test looks at -----------------------------------------------------

    def id_on_exchange(self, order: InFlightOrder) -> str:
        return self.stand_in.orders[order.client_order_id].exchange_order_id

    def sent_orders(self) -> List[Dict[str, Any]]:
        """The body of each request that places an order."""
        return [json.loads(request.body) for request in self.stand_in.requests_for(self.PLACE)]

    def lists(self) -> List[Dict[str, str]]:
        """The query of each request for a list of orders."""
        return [request.parameters for request in self.stand_in.requests_for(self.LIST)]

    @staticmethod
    def fills_of(order: InFlightOrder) -> List[TradeUpdate]:
        return list(order.order_fills.values())
