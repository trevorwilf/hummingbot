"""The smallest connector on PolledExchangeBase, for tests only. It talks to the stand-in exchange in the PlainDialect.

A test points it at the stand-in by patching REST_URL. The address below leads nowhere.
"""

import asyncio
import hashlib
import hmac
import importlib.util
import json
import os
import sys
import tempfile
import time
from contextlib import asynccontextmanager, contextmanager
from decimal import Decimal, InvalidOperation
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect, PolledStandIn
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

import aiohttp
from bidict import bidict
from sqlalchemy import create_engine, event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from hummingbot.client.config.client_config_map import MarketDataCollectionConfigMap
from hummingbot.client.settings import AllConnectorSettings, ConnectorSetting, ConnectorType
from hummingbot.connector.exchange_py_base import ExchangePyBase
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.connector.utilities.polled_exchange import polled_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledRefusalError,
)
from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import PolledExchangeBase, PolledOrderSnapshot
from hummingbot.connector.utilities.polled_exchange.polled_order_book_data_source import (
    PolledBook,
    PolledOrderBookDataSource,
)
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate, TradeUpdate
from hummingbot.core.data_type.order_book_tracker import OrderBookTracker
from hummingbot.core.data_type.order_book_tracker_data_source import OrderBookTrackerDataSource
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TradeFeeBase, TradeFeeSchema
from hummingbot.core.event.event_forwarder import EventForwarder
from hummingbot.core.event.event_logger import EventLogger
from hummingbot.core.event.events import MarketEvent
from hummingbot.core.web_assistant.auth import AuthBase
from hummingbot.core.web_assistant.connections.connections_factory import ConnectionsFactory
from hummingbot.core.web_assistant.connections.data_types import RESTRequest, WSRequest
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory
from hummingbot.model import HummingbotBase
from hummingbot.model.market_state import MarketState

REST_URL = "https://plain-exchange.invalid"

RATE_LIMITS = [
    RateLimit(limit_id=path, limit=1000, time_interval=1) for path in (
        PlainDialect.PAIRS_PATH, PlainDialect.QUOTES_PATH, PlainDialect.BALANCES_PATH, PlainDialect.PLACE_PATH,
        PlainDialect.CANCEL_PATH, PlainDialect.ORDER_PATH, PlainDialect.OPEN_ORDERS_PATH,
        PlainDialect.CHANGED_ORDERS_PATH)]

ORDER_STATE = {
    PlainDialect.OPEN: OrderState.OPEN,
    PlainDialect.PARTIALLY_FILLED: OrderState.PARTIALLY_FILLED,
    PlainDialect.FILLED: OrderState.FILLED,
    PlainDialect.CANCELED: OrderState.CANCELED,
    PlainDialect.EXPIRED: OrderState.CANCELED,
    PlainDialect.FAILED: OrderState.FAILED,
}


def rest_url(path_url: str, domain: Optional[str] = None) -> str:
    return REST_URL + path_url


def trade_id_of(client_order_id: str, filled: Decimal) -> str:
    """By the rule for trade ids: with everything that is filled up to this fill, as a plain decimal."""
    return f"{client_order_id}-{filled.normalize():f}"


def with_fingerprint(saved_order: Dict[str, Any], order_id: Optional[str] = None) -> Dict[str, Any]:
    """
    As if the connector had saved the order like that. This is the rule itself, and not the code of the connector.

    :param order_id: the id under which it is saved, if that is not the one that the order itself says.
    """
    covered = {name: value for name, value in saved_order.items() if name not in (
        "polled_fingerprint", "cumulative_fee_paid_base", "cumulative_fee_paid_quote")}
    text = json.dumps({order_id or saved_order["client_order_id"]: covered}, sort_keys=True)
    return {**saved_order, "polled_fingerprint": hashlib.sha256(text.encode()).hexdigest()}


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
    CAN_CANCEL_BY_CLIENT_ORDER_ID = True
    ONLY_NOT_FOUND_LOSES_AN_ORDER = True
    RECOGNIZES_NOT_FOUND_ORDERS = True

    web_utils = SimpleNamespace(public_rest_url=rest_url, private_rest_url=rest_url)

    def __init__(self, key: str, secret: str, trading_pairs: List[str], trading_required: bool = True,
                 balance_asset_limit: Optional[Dict[str, Dict[str, Decimal]]] = None):
        self._key = key
        self._secret = secret
        self._trading_pairs = trading_pairs
        self._trading_required = trading_required
        super().__init__(balance_asset_limit)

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
    def is_trading_required(self) -> bool:
        return self._trading_required

    def supported_order_types(self) -> List[OrderType]:
        return [OrderType.LIMIT]

    @staticmethod
    def _is_not_found(error: Exception) -> bool:
        return isinstance(error, PolledRefusalError) and (error.status, error.code) == PlainDialect.NOT_FOUND

    def _is_order_not_found_during_status_update_error(self, status_update_exception: Exception) -> bool:
        return self._is_not_found(status_update_exception)

    def _create_web_assistants_factory(self) -> WebAssistantsFactory:
        return WebAssistantsFactory(throttler=self._throttler, auth=self._auth)

    def _create_order_book_data_source(self) -> OrderBookTrackerDataSource:
        return PolledOrderBookDataSource(trading_pairs=self._trading_pairs, connector=self)

    def _initialize_trading_pair_symbols_from_exchange_info(self, exchange_info: Dict[str, Any]):
        self._set_trading_pair_symbol_map(bidict({row["pair"]: row["pair"] for row in exchange_info["pairs"]}))

    async def _format_trading_rules(self, exchange_info_dict: Dict[str, Any]) -> List[TradingRule]:
        rules = []
        for row in exchange_info_dict["pairs"]:
            amount_step = self._amount_step(Decimal(row["amount_step"]))
            if amount_step is not None:
                rules.append(TradingRule(
                    row["pair"],
                    min_order_size=Decimal(row["min_amount"]),
                    min_price_increment=Decimal(row["price_step"]),
                    min_base_amount_increment=amount_step,
                    min_notional_size=Decimal(row["min_value"])))
        return rules

    async def _update_trading_fees(self):
        pass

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

    async def _ask_for_account(self, path_url: str, params: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        try:
            return await self._api_get(path_url=path_url, params=params, is_auth_required=True)
        except PolledRefusalError as error:
            if error.status == PlainDialect.BAD_SIGNATURE[0]:
                raise PolledAuthError("The exchange refused the key or the signature.") from None
            raise

    async def _request_balances(self) -> Dict[str, Tuple[Decimal, Decimal]]:
        answer = await self._ask_for_account(PlainDialect.BALANCES_PATH)
        return {row["token"]: (Decimal(row["total"]), Decimal(row["available"])) for row in answer["balances"]}

    async def _request_order_snapshot(self, order: InFlightOrder) -> Optional[PolledOrderSnapshot]:
        try:
            row = await self._ask_for_account(
                PlainDialect.ORDER_PATH, params={"client_order_id": order.client_order_id})
        except PolledRefusalError as error:
            if self._is_not_found(error):
                return None
            raise
        if "client_order_id" not in row and "order_id" not in row:
            raise PolledAnswerIncompleteError("The answer is no report about an order.")
        return self._snapshot_of(row)

    @staticmethod
    def _snapshot_of(row: Dict[str, Any]) -> PolledOrderSnapshot:
        """
        Whatever is missing or cannot be read spoils only its own field. An error would hide that the exchange has shown the
        order that the row names.
        """
        def word(name, words):
            value = row.get(name)
            return words.get(value) if isinstance(value, str) else None  # no list can be looked up

        def number(name):
            """
            This exchange writes each number as a text. Decimal would take the true of JSON for 1, and an order would be
            filled by that. So what is no text is no number. It becomes a NaN, which spoils this report and no other one.
            """
            value = row.get(name)
            if value is None:
                return None
            try:
                return Decimal(value) if isinstance(value, str) else Decimal("NaN")
            except InvalidOperation:
                return Decimal("NaN")

        return PolledOrderSnapshot(
            client_order_id=row.get("client_order_id"), exchange_order_id=row.get("order_id"),
            trading_pair=row.get("pair"), is_buy=word("side", {"buy": True, "sell": False}),
            state=word("state", ORDER_STATE), cumulative_base=number("filled_amount"),
            cumulative_quote=number("filled_value"), average_price=number("average_price"), cumulative_fee=number("fee"),
            fee_token=row.get("fee_token"), update_time=row.get("updated_at"))

    async def _send_order(self, order: InFlightOrder) -> str:
        answer = await self._api_post(path_url=PlainDialect.PLACE_PATH, is_auth_required=True, data={
            "client_order_id": order.client_order_id,
            "pair": order.trading_pair,
            "side": order.trade_type.name.lower(),
            "type": order.order_type.name.lower(),
            "price": f"{order.price:f}",
            "amount": f"{order.amount:f}",
        })
        if answer.get("client_order_id") != order.client_order_id:
            raise PolledAnswerIncompleteError("The answer to the placing is not about this order.")
        return answer.get("order_id")

    def _is_place_refusal(self, error: Exception) -> bool:
        return isinstance(error, PolledRefusalError) and (error.status, error.code) in PlainDialect.PLACE_REFUSALS

    @staticmethod
    def _without_details(error: Exception) -> Exception:
        """The base class knows only the HTTP status. Where the code stands differs from exchange to exchange."""
        safe_error, answer = PolledExchangeBase._without_details(error), PolledExchangeBase._answer_of(error)
        code = answer.get("code") if isinstance(answer, dict) else None
        if isinstance(safe_error, PolledRefusalError) and isinstance(code, str):
            return PolledRefusalError(safe_error.status, code, safe_error.message)
        return safe_error

    async def _send_cancel(self, order: InFlightOrder) -> bool:
        try:
            answer = await self._api_post(
                path_url=PlainDialect.CANCEL_PATH, is_auth_required=True, data={"client_order_id": order.client_order_id})
        except PolledRefusalError as error:
            if self._is_not_found(error):  # this exchange says so of an order that has ended too
                return False
            raise
        if answer.get("client_order_id") != order.client_order_id:
            raise PolledAnswerIncompleteError("The answer to the cancel is not about this order.")
        self._note_shown(self._snapshot_of(answer), order.client_order_id)  # it says so only of an order that it has
        return True

    async def _request_open_orders(self, trading_pair: str) -> List[Tuple[List[PolledOrderSnapshot], Optional[int]]]:
        """The pages go by position, and each of them says how many open orders there are at its moment."""
        symbol = await self.exchange_symbol_associated_to_pair(trading_pair)
        pages, start = [], 0
        while start is not None:
            answer = await self._ask_for_account(
                PlainDialect.OPEN_ORDERS_PATH, params={"pair": symbol, "start": str(start)})
            rows, total, following = answer["orders"], answer["total"], answer["next"]
            if type(rows) is not list:
                raise PolledAnswerIncompleteError("A page of the open orders has no list of them.")
            if type(total) is not int:
                raise PolledAnswerIncompleteError("A page of the open orders does not say how many there are.")
            if following is not None and (type(following) is not int or following <= start):
                raise PolledAnswerIncompleteError("A page of the open orders names a next one that is not after it.")
            pages.append(([self._snapshot_of(row) for row in rows], total))
            start = following
        return pages


class PlainExchangeWithDepth(PlainPolledExchange):
    """
    For the tests of the prices and the order books. They are older than the guard that refuses each question about volumes in
    a class with the best prices only, and one of them asks for a volume. The guard is tested in test_polled_depth_guard.py.
    """

    ORDER_BOOK_IS_BEST_PRICES_ONLY = False


class PlainExchangeThatCannotSayNotFound(PlainPolledExchange):
    """
    For it an order that is not shown is only not shown, as in an exchange that has nothing but lists. It also needs the
    exchange order id for a cancel.
    """

    CAN_CANCEL_BY_CLIENT_ORDER_ID = False
    RECOGNIZES_NOT_FOUND_ORDERS = False

    def _is_order_not_found_during_status_update_error(self, status_update_exception: Exception) -> bool:
        return False


class PlainExchangeThatReadsNoOrders(PlainPolledExchange):
    """
    For the tests of placing, of holds and of damaged orders. They are older than the status pass, and say themselves what
    becomes known of an order. So this one asks the exchange for none:

    One of unknown outcome is never shown, and stays so. For any other one the pass depends on the two methods below, which
    fail unless a test patches them. That way a test decides whether a pass can read its order.

    They are older than the cancelling too, and one of them brings its own _place_cancel, whose answer it believes. The
    cancel_all of the connector believes only a pass. So this class keeps the one of Hummingbot. That of the connector is
    tested in test_polled_cancelling.py, also next to a damaged order.

    And they are older than the rule that new orders wait until the orders from before a restart were looked up. Nothing is
    looked up here, so nothing waits for it. The rule is tested in test_polled_restart.py.
    """

    cancel_all = ExchangePyBase.cancel_all

    def restore_tracking_states(self, saved_states: Dict[str, Any]):
        super().restore_tracking_states(saved_states)
        self._not_looked_up.clear()

    async def _request_order_snapshot(self, order: InFlightOrder) -> Optional[PolledOrderSnapshot]:
        if order.exchange_order_id not in (None, CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID):
            await self._all_trade_updates_for_order(order)
            await self._request_order_status(order)
        return None

    async def _all_trade_updates_for_order(self, order: InFlightOrder) -> List[TradeUpdate]:
        raise NotImplementedError

    async def _request_order_status(self, tracked_order: InFlightOrder) -> OrderUpdate:
        raise NotImplementedError


class HeldCancels:
    """
    For a test case with a connector and a stand-in, those of the exchanges too. The answer to a cancel can still show the
    order. So a test holds it back, and looks at what becomes of the order until then.
    """

    CANCEL_PATH = PlainDialect.CANCEL_PATH

    def hold_back_the_answers_to_cancels(self) -> List[asyncio.Event]:
        """The exchange gets each cancel at once. Its answer, whatever it is, arrives when the event with its number is set."""
        api_request, events = self.connector._api_request, []

        async def api_request_and_wait(path_url: str, **kwargs):
            if not self.CANCEL_PATH.endswith(path_url):  # a connector need not have the whole path there
                return await api_request(path_url, **kwargs)
            may_arrive = asyncio.Event()
            events.append(may_arrive)
            try:
                return await api_request(path_url, **kwargs)
            finally:
                await may_arrive.wait()

        self.patch(self.connector, "_api_request", api_request_and_wait)
        return events

    async def begin_to_cancel(self, order: InFlightOrder) -> asyncio.Future:
        """The whole way that a cancel of a strategy takes. The exchange has the request when this returns."""
        before = len(self.stand_in.requests_for(self.CANCEL_PATH))
        cancelling = asyncio.ensure_future(self.connector._execute_cancel(order.trading_pair, order.client_order_id))
        await self.until(lambda: len(self.stand_in.requests_for(self.CANCEL_PATH)) > before)
        return cancelling


class PlainExchangeTestCase(IsolatedAsyncioWrapperTestCase):
    """A stand-in exchange with two pairs and some money, and a connector that talks to it."""

    PAIR = "COIN-USD"
    OTHER_PAIR = "OTHER-USD"
    UTILS = "hummingbot.connector.exchange.plain_polled.plain_polled_utils"  # see set_default_fees
    CONNECTOR = PlainExchangeWithDepth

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
        self.patch(PlainPolledExchange, "BALANCE_POLL_INTERVAL", 0.0)  # each status pass asks for the balances
        self.ws_connect = self.patch(aiohttp.ClientSession, "ws_connect", side_effect=AssertionError("a WebSocket"))
        self.now = 1_000_000.0
        self.set_default_fees()
        self.connector = self.new_connector([self.PAIR, self.OTHER_PAIR])

    def set_default_fees(self, **changes):
        """
        The settings know this exchange until the end of the test, with these DEFAULT_FEES: 1 percent for a taker, and another
        percentage for a maker, so that a test sees which one was taken. For a connector that is made from now on.
        """
        schema = TradeFeeSchema(**{
            "maker_percent_fee_decimal": Decimal("0.002"), "taker_percent_fee_decimal": Decimal("0.01"), **changes})
        self.write_utils(f"DEFAULT_FEES = {schema!r}\n")
        self.assertEqual(repr(schema), repr(sys.modules[self.UTILS].DEFAULT_FEES))

    def write_utils(self, text: str):
        """
        The utils file of this exchange has this text. As for a real one it is a file of its own, and the settings make of it
        what they make of any other: they have the very object of the imported module, or 0 percent if there is none. Each
        call writes a new file: Python could take an old compiled one for one that is written in the same second.
        """
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = os.path.join(folder.name, "plain_polled_utils.py")
        with open(path, "w") as file:
            file.write(
                "from decimal import Decimal\n\n"
                "from hummingbot.core.data_type.trade_fee import TokenAmount, TradeFeeSchema\n\n"
                f"{text}")
        spec = importlib.util.spec_from_file_location(self.UTILS, path)
        utils = sys.modules[self.UTILS] = importlib.util.module_from_spec(spec)
        self.addCleanup(sys.modules.pop, self.UTILS, None)
        spec.loader.exec_module(utils)
        fees = AllConnectorSettings._validate_trade_fee_schema("plain_polled", getattr(utils, "DEFAULT_FEES", None))
        setting = ConnectorSetting(
            name="plain_polled", type=ConnectorType.Exchange, example_pair=self.PAIR, centralised=True,
            use_ethereum_wallet=False, trade_fee_schema=fees, config_keys=None, is_sub_domain=False,
            parent_name=None, domain_parameter=None, use_eth_gas_lookup=False)
        patcher = patch.dict(AllConnectorSettings.get_connector_settings(), {"plain_polled": setting})
        patcher.start()
        self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        await self.connector.stop_network()
        await self.connector._web_assistants_factory.close()
        self.ws_connect.assert_not_called()
        self.assertEqual([], [request for request in self.stand_in.requests if "Upgrade" in request.headers])
        await super().asyncTearDown()

    def new_connector(self, trading_pairs: List[str], **kwargs) -> PlainPolledExchange:
        dialect = self.stand_in.dialect
        return self.CONNECTOR(dialect.key, dialect.secret, trading_pairs, **kwargs)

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


class PlacingTestCase(PlainExchangeTestCase):
    """
    The connector has its rules, prices and balances, and the real recorder saves its orders in a database in memory. The
    loops of the connector do not run: a test says itself when it asks for something.
    """

    CONNECTOR = PlainExchangeThatReadsNoOrders
    CONFIG_FILE = "polled.yml"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.patch(MarketsRecorder, "_shared_instance", None)  # another test can have left one
        self.patch(CONSTANTS, "PRICE_MAX_AGE", 300.0)  # nobody polls for the prices here
        engine = create_engine("sqlite:///:memory:")
        HummingbotBase.metadata.create_all(engine)
        self.addCleanup(engine.dispose)
        self.sql = SimpleNamespace(get_new_session=lambda: Session(bind=engine))
        self.answered: List[str] = []  # see hold_the_answers
        self.start_recorder(self.connector)
        await self.prepare()

    def start_recorder(self, *connectors: PlainPolledExchange):
        self.recorder = MarketsRecorder(
            sql=self.sql, markets=list(connectors), config_file_path=self.CONFIG_FILE, strategy_name="polled",
            market_data_collection=MarketDataCollectionConfigMap(market_data_collection_enabled=False))
        self.recorder.start()

    async def prepare(self):
        self.created, self.failed = EventLogger(), EventLogger()
        self.connector.add_listener(MarketEvent.BuyOrderCreated, self.created)
        self.connector.add_listener(MarketEvent.SellOrderCreated, self.created)
        self.connector.add_listener(MarketEvent.OrderFailure, self.failed)
        self.connector._set_current_timestamp(self.now)
        await self.connector._update_trading_rules()
        await self.connector._update_quotes([self.PAIR, self.OTHER_PAIR])
        await self.connector._update_balances()

    def restore(self):
        """As after a crash: a new connector gets what was saved last, and nothing else. It has asked for nothing yet."""
        self.connector = self.new_connector([self.PAIR, self.OTHER_PAIR])
        self.start_recorder(self.connector)
        self.recorder.restore_market_states(self.CONFIG_FILE, self.connector)

    async def restart(self):
        self.restore()
        await self.prepare()

    def saved_orders(self) -> Dict[str, Any]:
        with self.sql.get_new_session() as session:
            row = session.query(MarketState).one_or_none()
            return {} if row is None else row.saved_state

    @contextmanager
    def without_saves(self):
        """For a with block. The database takes nothing, as if another program had locked it."""
        open_session = self.sql.get_new_session

        def refuse(*_):
            raise OperationalError("INSERT INTO a-statement", {}, Exception("database is locked"))

        def session_that_cannot_commit():
            session = open_session()
            event.listen(session, "before_commit", refuse)
            return session

        with patch.object(self.sql, "get_new_session", session_that_cannot_commit):
            yield

    def sent_orders(self, order_id: Optional[str] = None) -> List[Dict[str, str]]:
        """The body of each request to place an order, or to place this one."""
        bodies = [json.loads(request.body) for request in self.stand_in.requests_for(PlainDialect.PLACE_PATH)]
        return [body for body in bodies if order_id in (None, body["client_order_id"])]

    def start_order(self, trade_type: TradeType = TradeType.BUY, amount: Any = "1", price: Any = "100",
                    order_type: OrderType = OrderType.LIMIT, trading_pair: str = PlainExchangeTestCase.PAIR) -> str:
        start = self.connector.buy if trade_type is TradeType.BUY else self.connector.sell
        amount, price = (Decimal(value) if isinstance(value, str) else value for value in (amount, price))
        return start(trading_pair, amount, order_type, price)

    async def outcome_of(self, order_id: str) -> InFlightOrder:
        orders = self.connector._order_tracker
        await self.until(lambda: order_id in orders.all_orders and not orders.all_orders[order_id].is_pending_create)
        return orders.all_orders[order_id]

    async def place(self, *args, **kwargs) -> InFlightOrder:
        """See start_order. Waits until the connector has reported what became of the order."""
        return await self.outcome_of(self.start_order(*args, **kwargs))

    async def update(self, order_id: str, new_state: OrderState, exchange_order_id: Optional[str] = None):
        """The tracker hears this about the order, and not from a status pass."""
        await self.connector._order_tracker.process_order_update(OrderUpdate(
            client_order_id=order_id, exchange_order_id=exchange_order_id, trading_pair=self.PAIR,
            update_timestamp=self.now, new_state=new_state))

    def report(self, order_id: str, end: Optional[str] = None):
        """A status pass applies what the exchange says about the order. Before that the order ends there, if a test says how."""
        if end is not None:
            self.stand_in.end_order(order_id, end)
        row = self.stand_in.dialect._order_row(self.stand_in.orders[order_id])
        self.assertTrue(self.connector._use_reports([(order_id, self.connector._snapshot_of(row))]))

    def fill(self, order: InFlightOrder, amount: str, quote_amount: Optional[str] = None,
             fee: Optional[TradeFeeBase] = None):
        """The connector hears of this fill, as from a status request. Its trade id is the one of the rule."""
        value = Decimal(amount) * order.price if quote_amount is None else Decimal(quote_amount)
        self.connector._order_tracker.process_trade_update(TradeUpdate(
            trade_id=trade_id_of(order.client_order_id, order.executed_amount_base + Decimal(amount)),
            client_order_id=order.client_order_id,
            exchange_order_id=order.exchange_order_id, trading_pair=order.trading_pair, fill_timestamp=self.now,
            fill_price=order.price, fill_base_amount=Decimal(amount), fill_quote_amount=value,
            fee=fee or AddedToCostTradeFee()))

    def hold_the_rate_limit(self, path: str = PlainDialect.PLACE_PATH) -> Tuple[List[str], asyncio.Event]:
        """
        Each request with this path, by default each one that places an order, waits for this event before it leaves, as for
        the rate limit. The list has one entry for each of them that has come so far. No other request waits.
        """
        execute_task, waiting, may_go_on = self.connector._throttler.execute_task, [], asyncio.Event()

        @asynccontextmanager
        async def wait_for_capacity(limit_id):
            if limit_id == path:
                waiting.append(limit_id)
                await may_go_on.wait()
            async with execute_task(limit_id=limit_id):
                yield

        self.patch(self.connector._throttler, "execute_task", wait_for_capacity)
        return waiting, may_go_on

    def hold_the_answers(self) -> asyncio.Event:
        """
        Each order reaches the exchange, but its answer reaches the connector only after this event. self.answered has the
        orders that the exchange has answered.
        """
        send_order, may_arrive = self.connector._send_order, asyncio.Event()

        async def send(order):
            exchange_order_id = await send_order(order)
            self.answered.append(order.client_order_id)
            await may_arrive.wait()
            return exchange_order_id

        self.patch(self.connector, "_send_order", send)
        return may_arrive


class ReadingTestCase(PlacingTestCase):
    """
    The connector looks its orders up at the stand-in. A test fills or ends an order there, and then runs a pass with read().
    self.events has every event about an order, in the order in which they came.
    """

    CONNECTOR = PlainPolledExchange
    ORDER_PATH = PlainDialect.ORDER_PATH

    async def prepare(self):
        self.events: List[Any] = []
        self.forwarder = EventForwarder(self.events.append)  # the connector alone would not keep it
        for tag in (MarketEvent.BuyOrderCreated, MarketEvent.SellOrderCreated, MarketEvent.OrderFilled,
                    MarketEvent.BuyOrderCompleted, MarketEvent.SellOrderCompleted, MarketEvent.OrderCancelled,
                    MarketEvent.OrderFailure):
            self.connector.add_listener(tag, self.forwarder)
        await super().prepare()

    @property
    def event_names(self) -> List[str]:
        return [type(event).__name__ for event in self.events]

    async def restart_with(self, saved_orders: Dict[str, Any]):
        """As after a crash, if this had been saved last."""
        self.connector = self.new_connector([self.PAIR, self.OTHER_PAIR])
        self.start_recorder(self.connector)
        self.connector.restore_tracking_states(saved_orders)
        await self.prepare()

    async def read(self) -> bool:
        """One pass over the orders. False if one of them could not be read."""
        self.connector._has_read_failed = False
        await self.connector._update_order_status()
        return not self.connector._has_read_failed

    async def place(self, *args, **kwargs) -> InFlightOrder:
        """After a restart a pass comes first: no new order is accepted before the old ones were looked up."""
        if self.connector._not_looked_up:
            await self.read()
        return await super().place(*args, **kwargs)

    async def place_with_unknown_outcome(self, *args, **kwargs) -> InFlightOrder:
        """The exchange has the order, but the connector does not know that."""
        self.stand_in.refuse_next(PlainDialect.PLACE_PATH, 503, "BUSY", is_carried_out=True)
        order = await self.place(*args, **kwargs)
        self.assertEqual(CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID, order.exchange_order_id)
        return order

    def reads_of(self, order_id: Optional[str] = None) -> int:
        """How often the exchange was asked for this one order, or for any single one."""
        return sum(
            order_id in (None, request.parameters["client_order_id"])
            for request in self.stand_in.requests_for(self.ORDER_PATH))
