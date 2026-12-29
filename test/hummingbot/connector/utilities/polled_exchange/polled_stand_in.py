"""A stand-in for an exchange that is only asked, for the tests of the connectors. It listens on this computer only.

PolledStandIn holds the truth: orders, prices and balances. It also makes the faults that a test asks for, and it keeps
every request as evidence. Its dialect knows how one exchange talks:

    OPEN, PARTIALLY_FILLED, FILLED, CANCELED    what the exchange calls the state of an order
    BAD_SIGNATURE                               HTTP status and code for a request that is not signed as it has to be
    SECRET_HEADERS                            the headers that no log line may contain
    is_signed(request)                          whether the bytes that came are signed. It never uses the signer of a connector
    answer(stand_in, request)                   carries out the request, and gives HTTP status and answer
    refusal(status, code)                       HTTP status and answer of an error
    truncated(answer)                           the same list without the rows of this page
    secrets()                                   the values that no log line may contain

PlainDialect belongs to no exchange. All of it is made up, and its keys are made for each test.
"""

import hashlib
import hmac
import json
import math
import re
import secrets
import socketserver
import sys
import threading
import time
from dataclasses import dataclass, field
from decimal import Decimal
from email.message import Message
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple
from urllib.parse import parse_qsl


class _Server(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True

    def server_bind(self):
        # The original also asks for the name of this computer. No test needs it.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address):
        # A connector that no longer waits for an answer closes the connection. Every other error is one of the stand-in.
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


class StandInRequest(NamedTuple):
    method: str
    path: str  # without the query
    headers: Message
    body: bytes
    target: str  # path and query, as they came

    @property
    def query(self) -> str:
        return self.target.partition("?")[2]

    @property
    def parameters(self) -> Dict[str, str]:
        return dict(parse_qsl(self.query))


@dataclass
class StandInOrder:
    client_order_id: str
    exchange_order_id: str
    pair: str
    side: str
    order_type: str
    price: Decimal
    amount: Decimal
    state: str
    filled_base: Decimal = Decimal(0)
    filled_quote: Decimal = Decimal(0)
    fee: Optional[Decimal] = None  # of all fills together, not known if one of them came without
    is_ended: bool = False
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)


class StandInQuote(NamedTuple):
    bid: Decimal
    ask: Decimal
    age_seconds: float
    last: Optional[Decimal]


class PolledStandIn:
    def __init__(self, dialect):
        self.dialect = dialect
        self.requests: List[StandInRequest] = []
        self.moments: List[float] = []  # when each of them came, by time.monotonic()
        self.orders: Dict[str, StandInOrder] = {}  # by client order id, hidden ones too
        self.quotes: Dict[str, StandInQuote] = {}
        self.balances: Dict[str, Tuple[Decimal, Decimal]] = {}  # total and available
        self._hidden_until: Dict[str, float] = {}
        self._faults: List[Dict[str, Any]] = []
        self._lock = threading.RLock()
        self._port = 0
        self._server: Optional[_Server] = None
        self._thread: Optional[threading.Thread] = None
        self._has_stopped = threading.Event()

    # -- What a test sets up ------------------------------------------------------

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._port}"

    def start(self):
        """After a stop it comes back at the same address."""
        stand_in = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                stand_in._handle(self)

            do_POST = do_GET

            def log_message(self, *_):
                pass

        self._has_stopped = threading.Event()
        self._server = _Server(("127.0.0.1", self._port), Handler)
        self._port = self._server.server_port
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self._thread.start()

    def stop(self):
        if self._server is None:
            return
        self._has_stopped.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()
        self._server = None

    # In all of these a path can have {id} in place of an order id, and a method in front of it: "POST /orders/". Each of
    # them is about one request, the next one for this path. If the connection of a GET ends without an answer, aiohttp sends
    # it once more by itself: a connector sees that error only after two of these faults. It never repeats a POST.

    def refuse_next(self, path: str, status: int, code: str, retry_after: Optional[str] = None,
                    is_carried_out: bool = False, is_cut: bool = False, has_body: bool = True, is_closed: bool = False,
                    is_broken_off: bool = False):
        """
        The request gets an error. Its text has a key and an account, which no log line may contain. With is_cut only the
        first half of it arrives. Without a body only the status and the headers do. Then nothing comes any more, or with
        is_closed the connection ends. With is_broken_off the headers announce the whole body, and the connection ends in
        the middle of it.
        """
        self._add_fault(
            path, error=(status, code), retry_after=retry_after, is_carried_out=is_carried_out, is_cut=is_cut,
            has_headers=not has_body, is_closed=is_closed, is_broken_off=is_broken_off)

    def redirect_next(self, path: str, status: int):
        """The request is not carried out. The answer wants it to be sent once more, to the same address."""
        self._add_fault(path, redirect=status)

    def lose_next_answer(self, path: str, is_closed: bool = False, has_headers: bool = False):
        """
        The request is carried out, and no answer arrives. With is_closed the connection ends at once. With has_headers the
        answer begins as it should, but its body never comes.
        """
        self._add_fault(path, is_unanswered=True, is_closed=is_closed, has_headers=has_headers)

    def cut_next_answer(self, path: str):
        """The request is carried out. The answer arrives, but is only the first half of a text that can be read."""
        self._add_fault(path, is_cut=True)

    def drop_next_request(self, path: str, is_closed: bool = False):
        """The request is not carried out, and no answer arrives. With is_closed the connection ends at once."""
        self._add_fault(path, is_unanswered=True, is_dropped=True, is_closed=is_closed)

    def change_next_answer(self, path: str, **changes):
        """The request is carried out. Then these fields of the answer, or of each row of a list, are wrong or added."""
        self._add_fault(path, changes=changes)

    def truncate_next_list(self, path: str):
        """The answer lacks the rows of its page."""
        self._add_fault(path, is_truncated=True)

    def set_quote(self, pair: str, bid, ask, age_seconds: float = 0, last=None):
        """The price is always this old when it is asked for."""
        last = None if last is None else Decimal(str(last))
        self.quotes[pair] = StandInQuote(Decimal(str(bid)), Decimal(str(ask)), age_seconds, last)

    def set_balance(self, token: str, total, available):
        """Orders and fills do not change it: a test says what the exchange shows, and when."""
        self.balances[token] = (Decimal(str(total)), Decimal(str(available)))

    def fill(self, client_order_id: str, base_amount, price, fee=None):
        """Without a fee the fee of this fill is not known. Then the one of the whole order is not known either, for good."""
        base_amount, price = Decimal(str(base_amount)), Decimal(str(price))
        with self._lock:
            order = self.orders[client_order_id]
            if order.is_ended or order.filled_base + base_amount > order.amount:
                raise ValueError("The order has ended, or has not that much left.")
            fee_before = order.fee if order.filled_base else Decimal(0)
            order.fee = None if fee is None or fee_before is None else fee_before + Decimal(str(fee))
            order.filled_base += base_amount
            order.filled_quote += base_amount * price
            order.is_ended = order.filled_base == order.amount
            order.state = self.dialect.FILLED if order.is_ended else self.dialect.PARTIALLY_FILLED
            order.updated_at = time.time()

    def end_order(self, client_order_id: str, state: str):
        """The order ends by itself. The state is a word of the exchange, or one that no connector knows."""
        with self._lock:
            order = self.orders[client_order_id]
            order.state, order.is_ended, order.updated_at = state, True, time.time()

    def hide_order(self, client_order_id: str, seconds: Optional[float] = None):
        """No read shows the order, for ever or for a time. It does not have to exist yet."""
        self._hidden_until[client_order_id] = math.inf if seconds is None else time.monotonic() + seconds

    # -- What a test looks at -----------------------------------------------------

    def requests_for(self, path: str) -> List[StandInRequest]:
        return [request for request in self.requests if self._is_for(path, request)]

    def secrets(self) -> List[str]:
        """The values that no log line may contain: keys, account, signatures, and every query that came."""
        queries = [request.query for request in self.requests]
        headers = [request.headers.get(name) for request in self.requests for name in self.dialect.SECRET_HEADERS]
        return sorted({value for value in (*self.dialect.secrets(), *queries, *headers) if value})

    # -- What a dialect uses ------------------------------------------------------

    def place_order(self, client_order_id: str, pair: str, side: str, order_type: str, price,
                    amount) -> Optional[StandInOrder]:
        """None if there already is an order with this id."""
        if client_order_id in self.orders:
            return None
        order = StandInOrder(
            client_order_id=client_order_id, exchange_order_id=f"E-{secrets.token_hex(8)}", pair=pair, side=side,
            order_type=order_type, price=Decimal(price), amount=Decimal(amount), state=self.dialect.OPEN)
        self.orders[client_order_id] = order
        return order

    def find_order(self, order_id: str) -> Optional[StandInOrder]:
        """By either id, hidden or not."""
        return next(
            (order for order in self.orders.values() if order_id in (order.client_order_id, order.exchange_order_id)), None)

    def is_hidden(self, order: StandInOrder) -> bool:
        return time.monotonic() < self._hidden_until.get(order.client_order_id, -math.inf)

    def shown_orders(self) -> List[StandInOrder]:
        """What a read may show, the oldest one first."""
        return [order for order in self.orders.values() if not self.is_hidden(order)]

    # -- The server ---------------------------------------------------------------

    def _add_fault(self, path: str, **fault):
        with self._lock:
            self._faults.append({"path": path, **fault})

    @staticmethod
    def _is_for(path: str, request: StandInRequest) -> bool:
        method, _, path = path.rpartition(" ")
        pattern = re.escape(path).replace(re.escape("{id}"), "[^/]+")
        return method in ("", request.method) and re.fullmatch(pattern, request.path) is not None

    def _handle(self, handler: BaseHTTPRequestHandler):
        body = handler.rfile.read(int(handler.headers.get("Content-Length") or 0))
        request = StandInRequest(
            handler.command, handler.path.partition("?")[0], handler.headers, body, handler.path)
        has_stopped = self._has_stopped
        with self._lock:
            self.requests.append(request)
            self.moments.append(time.monotonic())
            fault = next((fault for fault in self._faults if self._is_for(fault["path"], request)), {})
            if fault:
                self._faults.remove(fault)
            status, answer = (0, None) if fault.get("is_dropped") else self._answer(request, fault)
        if fault.get("is_unanswered") and not fault.get("has_headers"):
            if not fault["is_closed"]:
                has_stopped.wait()
            return
        data = json.dumps(answer).encode("utf-8")
        if fault.get("is_cut"):
            data = data[:len(data) // 2]
        handler.send_response(status)
        if fault.get("retry_after"):
            handler.send_header("Retry-After", fault["retry_after"])
        if "redirect" in fault:
            handler.send_header("Location", handler.path)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        if fault.get("has_headers"):
            if not fault["is_closed"]:
                has_stopped.wait()
            return
        handler.wfile.write(data[:len(data) // 2] if fault.get("is_broken_off") else data)

    def _answer(self, request: StandInRequest, fault: Dict[str, Any]) -> Tuple[int, Any]:
        if "redirect" in fault:
            return fault["redirect"], {}
        # First of all, so that a test gets the error it asked for, and not the one for a bad signature.
        if "error" in fault and not fault["is_carried_out"]:
            return self.dialect.refusal(*fault["error"])
        if not self.dialect.is_signed(request):
            return self.dialect.refusal(*self.dialect.BAD_SIGNATURE)
        status, answer = self.dialect.answer(self, request)
        if "error" in fault:
            return self.dialect.refusal(*fault["error"])
        if "changes" in fault:
            is_list = isinstance(answer, list)
            answer = [{**row, **fault["changes"]} for row in answer] if is_list else {**answer, **fault["changes"]}
        if fault.get("is_truncated"):
            answer = self.dialect.truncated(answer)
        return status, answer


class PlainDialect:
    PAIRS_PATH = "/pairs"
    QUOTES_PATH = "/quotes"
    BALANCES_PATH = "/balances"
    PLACE_PATH = "/orders/place"
    CANCEL_PATH = "/orders/cancel"
    ORDER_PATH = "/orders/get"
    OPEN_ORDERS_PATH = "/orders/open"
    PAST_ORDERS_PATH = "/orders/history"
    CHANGED_ORDERS_PATH = "/orders/changed"
    PUBLIC_PATHS = (PAIRS_PATH, QUOTES_PATH)

    OPEN, PARTIALLY_FILLED, FILLED, CANCELED = "open", "partially_filled", "filled", "canceled"
    EXPIRED, FAILED = "expired", "failed"  # only end_order makes one of these
    BAD_SIGNATURE = (401, "BAD_SIGNATURE")
    NOT_FOUND = (404, "ORDER_NOT_FOUND")
    DUPLICATE_ID = (409, "DUPLICATE_ID")
    # After one of these there is no order. A connector may take no other answer for a refusal.
    PLACE_REFUSALS = (
        BAD_SIGNATURE, (422, "UNKNOWN_PAIR"), (422, "NOT_A_PLAIN_NUMBER"), (400, "NOT_ENOUGH_FUNDS"))
    SECRET_HEADERS = ("X-Plain-Key", "X-Plain-Signature")

    MAX_CLOCK_DIFFERENCE = 30
    PAGE_SIZE = 2

    def __init__(self):
        self.key = f"FAKE-KEY-{secrets.token_hex(8)}"
        self.secret = f"FAKE-SECRET-{secrets.token_hex(16)}"
        self.account = f"FAKE-ACCOUNT-{secrets.token_hex(4)}"
        self.pairs = ["COIN-USD", "OTHER-USD"]
        self.amount_step = "0.0001"
        self.only_accepts_cancels_of: Set[str] = set()  # client order ids: the answer is good, but the order stays open

    def is_signed(self, request: StandInRequest) -> bool:
        if request.path in self.PUBLIC_PATHS:
            return True
        sent_at = request.headers.get("X-Plain-Time", "")
        signed = f"{sent_at}{request.method}{request.target}".encode("utf-8") + request.body
        signature = hmac.new(self.secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
        return (
            request.headers.get("X-Plain-Key") == self.key and request.headers.get("X-Plain-Signature") == signature
            and sent_at.isdigit() and abs(int(sent_at) - time.time()) <= self.MAX_CLOCK_DIFFERENCE
        )

    def refusal(self, status: int, code: str) -> Tuple[int, Dict[str, str]]:
        return status, {"code": code, "message": f"key {self.key} of account {self.account} is refused"}

    @staticmethod
    def truncated(answer: Dict[str, Any]) -> Dict[str, Any]:
        """Only the total still tells that rows are missing."""
        return {**answer, "orders": [], "next": None}

    def secrets(self) -> List[str]:
        return [self.key, self.secret, self.account]

    def answer(self, stand_in: PolledStandIn, request: StandInRequest) -> Tuple[int, Any]:
        route, parameters = (request.method, request.path), request.parameters
        if route == ("GET", self.PAIRS_PATH):
            return 200, {"pairs": [
                {"pair": pair, "amount_step": self.amount_step, "price_step": "0.01", "min_amount": "0.001",
                 "min_value": "1"}
                for pair in self.pairs]}
        if route == ("GET", self.QUOTES_PATH):
            pairs = parameters.get("pairs", "").split(",")
            return 200, {"quotes": [self._quote_row(pair, stand_in.quotes[pair]) for pair in pairs if pair in stand_in.quotes]}
        if route == ("GET", self.BALANCES_PATH):
            return 200, {"balances": [
                {"token": token, "total": f"{total:f}", "available": f"{available:f}"}
                for token, (total, available) in stand_in.balances.items()]}
        if route == ("POST", self.PLACE_PATH):
            return self._place(stand_in, json.loads(request.body))
        if route == ("POST", self.CANCEL_PATH):
            order = stand_in.find_order(json.loads(request.body)["client_order_id"])
            if order is None or order.is_ended:
                return self.refusal(*self.NOT_FOUND)
            if order.client_order_id not in self.only_accepts_cancels_of:
                stand_in.end_order(order.client_order_id, self.CANCELED)
            return 200, {"client_order_id": order.client_order_id}
        if route == ("GET", self.ORDER_PATH):
            order = stand_in.find_order(parameters.get("client_order_id", ""))
            if order is None or stand_in.is_hidden(order):
                return self.refusal(*self.NOT_FOUND)
            return 200, self._order_row(order)
        if route in (("GET", self.OPEN_ORDERS_PATH), ("GET", self.PAST_ORDERS_PATH)):
            is_past = request.path == self.PAST_ORDERS_PATH
            orders = [order for order in stand_in.shown_orders() if order.is_ended == is_past
                      and parameters.get("pair", order.pair) == order.pair]
            start = int(parameters.get("start", "0"))
            end = start + self.PAGE_SIZE
            return 200, {
                "orders": [self._order_row(order) for order in orders[start:end]], "total": len(orders),
                "next": end if end < len(orders) else None}
        if route == ("GET", self.CHANGED_ORDERS_PATH):
            since = float(parameters["since"])
            orders = [order for order in stand_in.shown_orders() if order.updated_at >= since]
            return 200, {"orders": [self._order_row(order) for order in orders], "total": len(orders)}
        return self.refusal(404, "NO_SUCH_PATH")

    def _place(self, stand_in: PolledStandIn, body: Dict[str, str]) -> Tuple[int, Any]:
        if body["pair"] not in self.pairs:
            return self.refusal(422, "UNKNOWN_PAIR")
        for name in ("price", "amount"):
            if not isinstance(body[name], str) or not re.fullmatch(r"\d+(\.\d+)?", body[name]):
                return self.refusal(422, "NOT_A_PLAIN_NUMBER")
        order = stand_in.place_order(
            body["client_order_id"], body["pair"], body["side"], body["type"], body["price"], body["amount"])
        if order is None:
            return self.refusal(*self.DUPLICATE_ID)
        return 200, {"order_id": order.exchange_order_id, "client_order_id": order.client_order_id}

    @staticmethod
    def _quote_row(pair: str, quote: StandInQuote) -> Dict[str, Any]:
        return {
            "pair": pair, "bid": f"{quote.bid:f}", "ask": f"{quote.ask:f}",
            "last": None if quote.last is None else f"{quote.last:f}", "time": time.time() - quote.age_seconds}

    @staticmethod
    def _average_price(order: StandInOrder) -> Optional[str]:
        """
        With eight decimal places, or with fewer if the number would have more than 27 digits otherwise: a connector uses no
        report that has more. The exact fraction is rounded, and only once. A quotient that is rounded already can lie in
        the middle between two such numbers where the fraction does not, and would go to the wrong one.
        """
        if not order.filled_base:
            return None
        average = Fraction(order.filled_quote) / Fraction(order.filled_base)
        places = max(0, min(8, 27 - len(str(int(average)))))
        return f"{Decimal(round(average * 10 ** places)) / 10 ** places:f}"

    @staticmethod
    def _order_row(order: StandInOrder) -> Dict[str, Any]:
        return {
            "order_id": order.exchange_order_id, "client_order_id": order.client_order_id, "pair": order.pair,
            "side": order.side, "type": order.order_type, "price": f"{order.price:f}", "amount": f"{order.amount:f}",
            "state": order.state, "filled_amount": f"{order.filled_base:f}", "filled_value": f"{order.filled_quote:f}",
            "average_price": PlainDialect._average_price(order),
            "fee": None if order.fee is None else f"{order.fee:f}",
            "fee_token": None if order.fee is None else order.pair.split("-")[1], "created_at": order.created_at,
            "updated_at": order.updated_at}
