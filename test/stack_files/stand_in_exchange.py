"""A stand-in for NonKYC, for the tests of the owner's tools. It listens on this computer only.

It answers as upgrade/NONKYC_CONTRACT.md describes the exchange: the lists have their limits, a new trade pushes the
others to the next page, and a private request needs a signature over the address and the body. Its clock is an hour
ahead, so a tool that signs with its own time is refused. The key and the secret are made up for each test.
"""

import hashlib
import hmac
import json
import secrets
import socketserver
import threading
import time
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer

CLOCK_AHEAD_MS = 3600 * 1000
PUBLIC_PATHS = ("/time", "/market/getlist", "/market/orderbook")


class _Server(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True

    def server_bind(self):
        # The original also asks for the name of this computer. No test needs it.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class StandInExchange:
    def __init__(self, test):
        self.key, self.secret = secrets.token_hex(16), secrets.token_hex(32)
        self.orders = {}  # by the id of the exchange
        self.trades = []  # the newest one first
        self.arrivals = []  # trades that come while the pages are read, one after each page
        self.prices = {"asks": Decimal("400"), "bids": Decimal("399")}
        self.fills_at_once = Decimal(1)  # the part of a new order that fills
        self.other_fee = None  # an asset and an amount: each trade pays its fee with it, and not in the quote asset
        self.requests = []  # method, path, query and body
        self.moments = []  # when each of them came
        self.on_request = lambda: None
        self._faults = []

        stand_in = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                stand_in._answer(self, "GET", "")

            def do_POST(self):
                stand_in._answer(self, "POST", self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8"))

            def log_message(self, *_):
                pass

        server = _Server(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        test.addCleanup(thread.join)
        test.addCleanup(server.server_close)
        test.addCleanup(server.shutdown)
        self.host = f"http://127.0.0.1:{server.server_port}"
        self.url = f"{self.host}/api/v2"

    # -- What a test sets up ------------------------------------------------------

    def add_order(self, client_id="", symbol="XMR/USDT", side="buy", quantity="1", price="400", is_active=True,
                  order_type="limit"):
        order = {
            "id": secrets.token_hex(12), "userProvidedId": client_id, "symbol": symbol,
            "market": {"id": secrets.token_hex(12), "symbol": symbol}, "side": side, "type": order_type,
            "price": str(price), "quantity": str(quantity), "isActive": is_active,
            "status": "Active" if is_active else "Filled", "createdAt": 1, "updatedAt": 1, "trades": [],
        }
        self.orders[order["id"]] = order
        return order

    def new_trade(self, order, quantity, timestamp):
        """A trade that belongs to the order. It is not in the list of all trades yet."""
        trade = {
            "id": secrets.token_hex(12), "side": order["side"].capitalize(), "triggeredBy": "sell",
            "price": order["price"], "quantity": str(quantity), "alternateFeeAsset": None, "alternateFee": None,
            "fee": str(Decimal(str(quantity)) * Decimal(order["price"]) * Decimal("0.002")),
        }
        if self.other_fee:
            trade.update(alternateFeeAsset=self.other_fee[0], alternateFee=self.other_fee[1], fee="0")
        order["trades"].append({**trade, "createdAt": timestamp, "updatedAt": timestamp})
        return {**trade, "orderid": order["id"], "market": order["market"], "timestamp": timestamp}

    def add_trade(self, order, quantity, timestamp):
        self.trades.insert(0, self.new_trade(order, quantity, timestamp))

    def refuse_next(self, path, status, code, retry_after=None, is_carried_out=False):
        """The next request for this path gets an error. Its text has everything that no tool may print."""
        self._faults.append({
            "path": path, "error": (status, code), "retry_after": retry_after, "is_carried_out": is_carried_out})

    def lose_next_answer(self, path):
        """The next request for this path is carried out, and then the connection ends without an answer."""
        self._faults.append({"path": path, "is_lost": True})

    def change_next_answer(self, path, **changes):
        """The next request for this path is carried out, and then these fields of the answer are wrong."""
        self._faults.append({"path": path, "changes": changes})

    # -- What a test looks at -----------------------------------------------------

    def bodies(self, path):
        return [json.loads(body) for _, requested, _, body in self.requests if requested == path]

    def secrets(self):
        """Everything of this exchange that no tool may print."""
        ids = [value for order in self.orders.values() for value in (order["id"], order["userProvidedId"]) if value]
        return [self.key, self.secret, self.host, *ids, *(trade["id"] for trade in self.trades)]

    # -- The exchange -------------------------------------------------------------

    def _answer(self, handler, method, body):
        path, _, query = handler.path.partition("?")
        path = path[len("/api/v2"):]
        self.on_request()
        self.requests.append((method, path, query, body))
        self.moments.append(time.monotonic())
        fault = next((fault for fault in self._faults if path.startswith(fault["path"])), {})
        if fault:
            self._faults.remove(fault)
        if path not in PUBLIC_PATHS and not self._is_signed(handler, body):
            status, answer = 401, self._error(1002)
        else:
            if "error" not in fault or fault["is_carried_out"]:
                parameters = dict(part.split("=") for part in query.split("&") if part)
                status, answer = self._carry_out(path, parameters, json.loads(body or "null"))
            if "error" in fault:
                status, answer = fault["error"][0], self._error(fault["error"][1])
            if "changes" in fault:
                answer = {**answer, **fault["changes"]}
            if "is_lost" in fault:
                handler.close_connection = True
                return
        data = json.dumps(answer).encode("utf-8")
        handler.send_response(status)
        if fault.get("retry_after"):
            handler.send_header("Retry-After", fault["retry_after"])
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    def _is_signed(self, handler, body):
        nonce = handler.headers.get("X-API-NONCE", "")
        signed = f"{self.key}{self.host}{handler.path}{body}{nonce}"
        signature = hmac.new(self.secret.encode(), signed.encode(), hashlib.sha256).hexdigest()
        return (
            handler.headers.get("X-API-KEY") == self.key and handler.headers.get("X-API-SIGN") == signature
            and abs(int(nonce) - self._now_ms()) < 60000
        )

    def _error(self, code):
        return {"error": {"code": code, "message": f"key {self.key} of owner@mail.example at 203.0.113.7 is refused"}}

    @staticmethod
    def _now_ms():
        return int(time.time() * 1000) + CLOCK_AHEAD_MS

    def _carry_out(self, path, parameters, body):
        if path == "/time":
            return 200, {"serverTime": self._now_ms()}
        if path == "/market/getlist":
            return 200, [
                {"symbol": symbol, "isActive": True, "priceDecimals": 2, "quantityDecimals": 4, "minQuote": 1,
                 "isMinQuoteActive": True} for symbol in ("BTC/USDT", "XMR/USDT")]
        if path == "/market/orderbook":
            away = {"asks": 1, "bids": -1}
            return 200, {
                side: [{"price": str(price + away[side] * level), "quantity": "10"} for level in range(3)]
                for side, price in self.prices.items()}
        if path == "/account/orders":
            rows = [order for order in self.orders.values() if order["isActive"] or parameters["status"] == "all"]
            without = ("trades", "market")
            return 200, [
                {name: value for name, value in order.items() if name not in without}
                for order in rows[:int(parameters["limit"])]]
        if path == "/account/trades":
            rows = [trade for trade in self.trades if trade["timestamp"] >= int(parameters["since"])]
            start = int(parameters["skip"])
            page = rows[start:start + min(int(parameters["limit"]), 500)]
            if self.arrivals:
                self.trades.insert(0, self.arrivals.pop(0))
            return 200, page
        if path.startswith("/getorderwithtrades/"):
            order = self._find(path.rsplit("/", 1)[1])
            return (200, self._with_amounts(order)) if order else (400, self._error(20002))
        if path == "/createorder":
            order = self.add_order(
                body["userProvidedId"], body["symbol"], body["side"], body["quantity"], body["price"],
                order_type=body["type"])
            if self.fills_at_once:
                self.add_trade(order, Decimal(order["quantity"]) * self.fills_at_once, self._now_ms())
            if self.fills_at_once == 1:
                order.update(isActive=False, status="Filled")
            return 200, self._with_amounts(order)
        if path == "/cancelorder":
            order = self.orders.get(body["id"])  # not by the client id: the tools have to use the other one
            if order is None or not order["isActive"]:
                return 400, self._error(20002)
            order.update(isActive=False, status="Cancelled")
            return 200, {"success": True, "id": order["id"]}
        return 404, self._error(404)

    def _find(self, order_id):
        return self.orders.get(order_id) or next(
            (order for order in self.orders.values() if order["userProvidedId"] == order_id), None)

    @staticmethod
    def _with_amounts(order):
        executed = sum(Decimal(trade["quantity"]) for trade in order["trades"])
        return {
            **order, "executedQuantity": str(executed), "remainQuantity": str(Decimal(order["quantity"]) - executed)}
