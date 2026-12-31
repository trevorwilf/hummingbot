"""How Webull talks, for the stand-in exchange. It uses nothing of the connector: the paths, the words and the check of the
signature stand here once more, so that a mistake in the connector is noticed.

From the documentation (docs/webull) are the paths, the words for the states, the signature, HTTP 401 for refused credentials,
the code INVALID_TOKEN for a wrong signature, the answers "Order not present." and "Invalid account or insufficient
permissions", and that an order is looked up and cancelled by account_id and client_order_id. So are the names of the fields of
the accounts, the balances, the positions, the instruments, the prices and one order, that their numbers are texts, their
parameters, and that one request gives the prices of 20 symbols at most. So is the body of the request that places an order,
with the values that a limit order for a coin can have, and that a client_order_id has 32 characters at most. The list of the
open orders is for all symbols, has the same fields for each order as the answer about one, and names no total. Only its last
page has no pagination_key.

Made up are the keys and the account of each test, the text of every other error, how far the clock may be off, and what a
cancel of an order that has ended is answered. So are all amounts and prices, how many instruments or orders are on a page, the
form of the key for the next page, that the oldest order comes first, that the answer about the prices leaves out a symbol
without any, and the code for a wrong category or a wrong key of a page. For an order that is not written as documented, or
whose client_order_id is there already, the codes are made up. So is that the average price of the fills has eight decimal
places, and that an order whose fee nobody knows has no commission in it.

The history uses the same pages and order rows as the open orders. Its date coverage and visibility of manual orders and
partial fills are assumptions, see docs/webull_unproven.md. A parameter outside READ_PARAMETERS gets HTTP 501. A test can
also put an order into the stand-in with place_order. The answer about one order has only its two ids, unless a test sets
shows_details: then it has the documented fields. The list of the open orders always has them.
"""

import base64
import calendar
import hashlib
import hmac
import json
import re
import secrets
import time
from datetime import datetime, timezone
from decimal import Decimal
from fractions import Fraction
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import (
    PolledStandIn,
    StandInOrder,
    StandInQuote,
    StandInRequest,
)
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qsl, quote


class WebullDialect:
    ACCOUNTS_PATH = "/trading/accounts/list"
    BALANCES_PATH = "/trading/assets/balances/get"
    POSITIONS_PATH = "/trading/assets/positions/list"
    PLACE_PATH = "/trading/orders/place"
    CANCEL_PATH = "/trading/orders/cancel"
    ORDER_PATH = "/trading/orders/get"
    OPEN_ORDERS_PATH = "/trading/orders/open-orders/list"
    PAST_ORDERS_PATH = "/trading/orders/historical-orders/list"
    INSTRUMENTS_PATH = "/trading/instruments/crypto/profiles/list"
    SNAPSHOTS_PATH = "/market-data/crypto/snapshots/list"
    PATHS = (
        ACCOUNTS_PATH, BALANCES_PATH, POSITIONS_PATH, PLACE_PATH, CANCEL_PATH, ORDER_PATH, OPEN_ORDERS_PATH, PAST_ORDERS_PATH,
        INSTRUMENTS_PATH, SNAPSHOTS_PATH)
    READ_PARAMETERS = {
        ACCOUNTS_PATH: set(), BALANCES_PATH: {"account_id"}, POSITIONS_PATH: {"account_id"},
        INSTRUMENTS_PATH: {"category", "pagination_key"}, SNAPSHOTS_PATH: {"category", "symbols"},
        OPEN_ORDERS_PATH: {"account_id", "pagination_key"},
        PAST_ORDERS_PATH: {"account_id", "start_date", "end_date", "pagination_key"}}
    CATEGORY = "US_CRYPTO"
    MAX_SYMBOLS = 20
    # Of an order that is placed: the only values that a limit order for an amount of a coin can have, and its other fields.
    ORDER_VALUES = {
        "combo_type": ("NORMAL",), "instrument_type": ("CRYPTO",), "market": ("US",), "order_type": ("LIMIT",),
        "entrust_type": ("QTY",), "side": ("BUY", "SELL"), "time_in_force": ("DAY", "GTC")}
    OTHER_ORDER_FIELDS = ("client_order_id", "symbol", "limit_price", "quantity")

    PENDING, OPEN, PARTIALLY_FILLED = "PENDING", "SUBMITTED", "PARTIAL_FILLED"
    FILLED, CANCELED, FAILED = "FILLED", "CANCELLED", "FAILED"

    BAD_SIGNATURE = (401, "INVALID_TOKEN")
    NOT_FOUND = (417, "OPENAPI_PARAM_ERR", "Order not present.")
    NO_ACCESS = (403, "ACCOUNT_ACCESS_DENIED", "Invalid account or insufficient permissions")
    WRONG_PARAMETER = (417, "INVALID_PARAMETER")
    HAS_ENDED = (417, "MADE_UP_ORDER_HAS_ENDED")
    NOT_AS_DOCUMENTED = (417, "MADE_UP_NOT_AS_DOCUMENTED")
    DUPLICATE_ID = (417, "MADE_UP_DUPLICATE_ID")
    NOT_IN_THIS_DIALECT = (501, "MADE_UP_NOT_IN_THIS_DIALECT")

    SECRET_HEADERS = ("x-app-key", "x-signature", "x-access-token")
    SIGNED_HEADERS = (
        "host", "x-app-key", "x-signature-algorithm", "x-signature-nonce", "x-signature-version", "x-timestamp")
    FIXED_HEADERS = {"x-signature-algorithm": "HMAC-SHA256", "x-signature-version": "1.0", "x-version": "v3"}
    TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
    MAX_CLOCK_DIFFERENCE = 300

    def __init__(self):
        self.app_key = f"FAKE-KEY-{secrets.token_hex(8)}"
        self.app_secret = f"FAKE-SECRET-{secrets.token_hex(16)}"
        self.account_id = f"FAKE-ACCOUNT-{secrets.token_hex(4)}"
        self.access_token = ""  # a test that sets it has two-factor authentication: each request needs the token then
        self.account_classes = ["INDIVIDUAL_CASH", "CRYPTO"]  # of the accounts that the key gives access to
        self.instruments = [self.instrument("BTCUSD"), self.instrument("ETHUSD")]
        self.page_size = 100  # of the instruments
        self.order_page_size = 100
        self.buying_power: Optional[Decimal] = None  # independently of cash and its frozen part
        self.history_by_placement = False  # Both interpretations of the date filter are unproven.
        self.missing_from_history: Set[str] = set()  # a lag in the list only
        self.manual_orders: Set[str] = set()  # no client order id is given for these
        self.bid_size, self.ask_size = "3.5", "4.25"
        self.shows_details = False  # of an order that is asked for: all documented fields instead of its two ids
        self.only_accepts_cancels_of: Set[str] = set()  # client order ids: the answer is good, but the order stays open

    @classmethod
    def instrument(cls, symbol: Any, **changes) -> Dict[str, Any]:
        """One that can be traded, unless a change says something else."""
        return {
            "name": symbol, "instrument_id": "951007842", "exchange_code": "CCC", "category": cls.CATEGORY, "symbol": symbol,
            "status": "OC", "min_trade_amt": "1.0", "max_trade_amt": "100000", "min_trade_qty": "0.0001",
            "max_trade_qty": "5000", "price_step": "0.01", "lot_size": "0.0001", "currency": "USD", **changes}

    def is_signed(self, request: StandInRequest) -> bool:
        """
        A nonce that comes twice is not refused here: nobody knows what Webull says to that. A test that needs to know whether a
        request was repeated looks at the requests that came.
        """
        headers = request.headers
        if "x-app-secret" in headers or any(self.app_secret in value for value in headers.values()):
            return False
        if self.access_token and headers.get("x-access-token") != self.access_token:
            return False
        if request.method == "POST" and headers.get_content_type() != "application/json":
            return False
        return (
            headers.get("x-app-key") == self.app_key
            and all(headers.get(name) == value for name, value in self.FIXED_HEADERS.items())
            and bool(headers.get("x-signature-nonce"))
            and self._is_recent(headers.get("x-timestamp", ""))
            and headers.get("x-signature") == self.expected_signature(request)
        )

    def expected_signature(self, request: StandInRequest) -> str:
        """
        Over the bytes that came. Written from docs/webull/authentication_signature.md, not from the signer. The guide does not
        say how a header and a parameter of the query with the same name are joined. The connector sends no such request.
        """
        fields = [(name, request.headers.get(name, "")) for name in self.SIGNED_HEADERS]
        fields += parse_qsl(request.query, keep_blank_values=True)
        merged = [
            name + "=" + "&".join(value for other, value in fields if other == name) for name in sorted(dict(fields))]
        text = request.path + "&" + "&".join(merged)
        if request.body:
            text += "&" + hashlib.sha256(request.body).hexdigest().upper()
        key = (self.app_secret + "&").encode("utf-8")
        return base64.b64encode(hmac.digest(key, quote(text, safe="").encode("ascii"), "sha256")).decode("ascii")

    def refusal(self, status: int, code: str, message: Optional[str] = None) -> Tuple[int, Dict[str, str]]:
        """Without a documented message the text is made up, and has what no log line may contain."""
        return status, {
            "error_code": code, "message": message or f"key {self.app_key} of account {self.account_id} is refused"}

    @staticmethod
    def truncated(answer: Any) -> Any:
        """Nothing tells that rows are missing: Webull gives no total. The key for the next page is still there."""
        return [] if isinstance(answer, list) else {**answer, "data": []}

    def secrets(self) -> List[str]:
        return [self.app_key, self.app_secret, self.account_id, self.access_token]

    def answer(self, stand_in: PolledStandIn, request: StandInRequest) -> Tuple[int, Any]:
        route = (request.method, request.path)
        if request.method == "GET" and request.path in self.READ_PARAMETERS:
            return self._read(stand_in, request.path, request.parameters)
        if route == ("GET", self.ORDER_PATH):
            sent = request.parameters
        elif route in (("POST", self.CANCEL_PATH), ("POST", self.PLACE_PATH)):
            sent = json.loads(request.body)
        else:
            return self.refusal(*self.NOT_IN_THIS_DIALECT)
        if not isinstance(sent, dict):
            return self.refusal(*self.NOT_AS_DOCUMENTED)
        if sent.get("account_id") != self.account_id:
            return self.refusal(*self.NO_ACCESS)
        if request.path == self.PLACE_PATH:
            return self._place(stand_in, sent)
        # By the id of the client only: with the order_id of the exchange the answer is "Order not present." too.
        order = stand_in.orders.get(sent.get("client_order_id"))
        if request.path == self.ORDER_PATH:
            if order is None or stand_in.is_hidden(order):
                return self.refusal(*self.NOT_FOUND)
            return 200, self.order_detail(order) if self.shows_details else self._order_row(order)
        if order is None:
            return self.refusal(*self.NOT_FOUND)
        if order.is_ended:
            return self.refusal(*self.HAS_ENDED)
        if order.client_order_id not in self.only_accepts_cancels_of:
            stand_in.end_order(order.client_order_id, self.CANCELED)
        return 200, self._order_row(order)

    def _read(self, stand_in: PolledStandIn, path: str, sent: Dict[str, str]) -> Tuple[int, Any]:
        known = self.READ_PARAMETERS[path]
        if not set(sent) <= known:
            return self.refusal(*self.NOT_IN_THIS_DIALECT)
        if "account_id" in known and sent.get("account_id") != self.account_id:
            return self.refusal(*self.NO_ACCESS)
        if "category" in known and sent.get("category") != self.CATEGORY:
            return self.refusal(*self.WRONG_PARAMETER)
        if path == self.ACCOUNTS_PATH:
            return 200, self._accounts()
        if path == self.BALANCES_PATH:
            return 200, self._balances(stand_in)
        if path == self.POSITIONS_PATH:
            return 200, [self.position(token, total) for token, (total, _) in stand_in.balances.items() if token != "USD"]
        if path == self.INSTRUMENTS_PATH:
            return self._page_of(self.instruments, self.page_size, sent.get("pagination_key"))
        if path == self.OPEN_ORDERS_PATH:
            orders = [self.order_detail(order) for order in stand_in.shown_orders() if not order.is_ended]
            return self._page_of(orders, self.order_page_size, sent.get("pagination_key"))
        if path == self.PAST_ORDERS_PATH:
            try:
                start, end = (datetime.strptime(sent[name], "%Y-%m-%d").date() for name in ("start_date", "end_date"))
            except (KeyError, ValueError):
                return self.refusal(*self.WRONG_PARAMETER)
            orders = []
            for order in stand_in.shown_orders():
                moment = order.created_at if self.history_by_placement else order.updated_at
                day = datetime.fromtimestamp(moment, timezone.utc).date()
                if (not start <= day <= end or order.client_order_id in self.missing_from_history
                        or not (order.is_ended or order.filled_base)):
                    continue
                group = self.order_detail(order)
                if order.client_order_id in self.manual_orders:
                    del group["client_order_id"]
                    del group["orders"][0]["client_order_id"]
                orders.append(group)
            return self._page_of(orders, self.order_page_size, sent.get("pagination_key"))
        symbols = sent.get("symbols", "").split(",")
        if len(symbols) > self.MAX_SYMBOLS:
            return self.refusal(*self.WRONG_PARAMETER)
        quotes = {pair.replace("-", ""): quote for pair, quote in stand_in.quotes.items()}
        return 200, [self.snapshot(symbol, quotes[symbol]) for symbol in symbols if symbol in quotes]

    def _accounts(self) -> List[Dict[str, str]]:
        """
        The first crypto account has the account_id. The names of all others begin with it, so a check of the log lines for
        the account_id finds them too.
        """
        rows, first = [], self.account_classes.index("CRYPTO") if "CRYPTO" in self.account_classes else None
        for index, account_class in enumerate(self.account_classes):
            account_id = self.account_id if index == first else f"{self.account_id}-{index}"
            rows.append({
                "user_id": f"{self.account_id}-USER", "account_id": account_id, "account_number": f"{account_id}-NUMBER",
                "account_type": "CASH", "account_label": account_class.replace("_", " ").title(),
                "account_class": account_class})
        return rows

    def _balances(self, stand_in: PolledStandIn) -> Dict[str, Any]:
        total, available = stand_in.balances["USD"]
        power = available if self.buying_power is None else self.buying_power
        return {
            "total_asset_currency": "USD", "total_cash_balance": f"{total:f}", "total_market_value": "0.0",
            "total_unrealized_profit_loss": "0.0", "total_net_liquidation_value": f"{total:f}", "total_day_profit_loss": "0.0",
            "account_currency_assets": [self.currency(total, total - available, power)]}

    @staticmethod
    def currency(cash_balance, frozen_amount, buying_power, **changes) -> Dict[str, Any]:
        return {
            "currency": "USD", "cash_balance": f"{cash_balance}", "frozen_amount": f"{frozen_amount}",
            "buying_power": f"{buying_power}", "market_value": "0.0", "unrealized_profit_loss": "0.0", **changes}

    @staticmethod
    def position(token: str, quantity, **changes) -> Dict[str, Any]:
        return {
            "position_id": f"MADE-UP-{token}", "currency": "USD", "quantity": f"{quantity}", "symbol": f"{token}USD",
            "option_strategy": "SINGLE", "instrument_type": "CRYPTO", "last_price": "1.0", "cost_price": "1.0",
            "unrealized_profit_loss": "0.0", **changes}

    def _page_of(self, rows: List[Dict[str, Any]], size: int, key: Optional[str]) -> Tuple[int, Any]:
        """The made-up keys have signs that are encoded in a query."""
        keys = {self.page_key(start): start for start in range(size, len(rows), size)}
        if key is not None and key not in keys:
            return self.refusal(*self.WRONG_PARAMETER)
        start = keys.get(key, 0)
        answer, following = {"data": rows[start:start + size]}, start + size
        return 200, {**answer, "pagination_key": self.page_key(following)} if following < len(rows) else answer

    @staticmethod
    def page_key(start: int) -> str:
        return f"MADE-UP+{start}/=="

    def snapshot(self, symbol: str, quote_of_symbol: StandInQuote) -> Dict[str, Any]:
        bid, ask, age_seconds, last = quote_of_symbol
        quoted_at = int((time.time() - age_seconds) * 1000)
        row = {
            "instrument_id": "913256135", "symbol": symbol, "pre_close": "101.0", "last_trade_time": quoted_at,
            "quote_time": str(quoted_at), "bid": f"{bid:f}", "bid_size": self.bid_size, "ask": f"{ask:f}",
            "ask_size": self.ask_size}
        return row if last is None else {**row, "price": f"{last:f}"}

    def _is_recent(self, text: str) -> bool:
        try:
            sent_at = time.strptime(text, self.TIME_FORMAT)
        except ValueError:
            return False
        # strptime also takes numbers without their leading zero.
        is_in_the_form = time.strftime(self.TIME_FORMAT, sent_at) == text
        return is_in_the_form and abs(calendar.timegm(sent_at) - time.time()) <= self.MAX_CLOCK_DIFFERENCE

    def _place(self, stand_in: PolledStandIn, sent: Dict[str, Any]) -> Tuple[int, Any]:
        """One order at a time, and written exactly as documented."""
        orders = sent.get("new_orders")
        is_one = isinstance(orders, list) and len(orders) == 1 and isinstance(orders[0], dict)
        if set(sent) != {"account_id", "new_orders"} or not is_one or not self._is_as_documented(orders[0]):
            return self.refusal(*self.NOT_AS_DOCUMENTED)
        [order] = orders
        placed = stand_in.place_order(
            order["client_order_id"], f"{order['symbol'][:-len('USD')]}-USD", order["side"], order["order_type"],
            order["limit_price"], order["quantity"])
        return self.refusal(*self.DUPLICATE_ID) if placed is None else (200, self._order_row(placed))

    def _is_as_documented(self, order: Dict[str, Any]) -> bool:
        return (
            set(order) == {*self.ORDER_VALUES, *self.OTHER_ORDER_FIELDS}
            and all(isinstance(value, str) for value in order.values())
            and all(order[name] in values for name, values in self.ORDER_VALUES.items())
            and 1 <= len(order["client_order_id"]) <= 32
            and order["symbol"] in [row["symbol"] for row in self.instruments if row["status"] == "OC"]
            and all(re.fullmatch(r"[0-9]+(\.[0-9]{1,8})?", order[name]) and Decimal(order[name]) > 0
                    for name in ("limit_price", "quantity")))

    @staticmethod
    def _order_row(order: StandInOrder) -> Dict[str, str]:
        return {"client_order_id": order.client_order_id, "order_id": order.exchange_order_id}

    @classmethod
    def order_detail(cls, order: StandInOrder, **changes) -> Dict[str, Any]:
        """The changes are for the one row in it."""
        row = {
            **cls._order_row(order), "symbol": order.pair.replace("-", ""), "instrument_type": "CRYPTO", "entrust_type": "QTY",
            "order_type": order.order_type, "side": order.side, "time_in_force": "GTC", "status": order.state,
            "limit_price": f"{order.price:f}", "total_quantity": f"{order.amount:f}",
            "filled_quantity": f"{order.filled_base:f}", "filled_price": None, "place_time_at": cls.time_at(order.created_at)}
        if order.filled_base:
            average = Fraction(order.filled_quote) / Fraction(order.filled_base)
            row["filled_price"] = f"{Decimal(round(average * 10 ** 8)) / 10 ** 8:f}"
            row["filled_time_at"] = cls.time_at(order.updated_at)
        if order.fee is not None:
            row["commission"] = {"actual_commission": f"{order.fee:f}", "receivable_commission": f"{order.fee:f}"}
            row["fees"] = []
        return {
            "client_order_id": order.client_order_id, "combo_order_id": f"MADE-UP-{order.exchange_order_id}",
            "combo_type": "NORMAL", "orders": [{**row, **changes}]}

    @staticmethod
    def time_at(seconds: float) -> str:
        """In UTC, as 2025-11-11T05:44:35.385Z."""
        return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
