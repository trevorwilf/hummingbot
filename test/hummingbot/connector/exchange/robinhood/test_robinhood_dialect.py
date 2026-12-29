"""The stand-in in the dialect of Robinhood. The tests of the connector believe what it says."""

import time
import uuid
from datetime import datetime, timedelta, timezone
from test.hummingbot.connector.exchange.robinhood.robinhood_dialect import RobinhoodDialect, RobinhoodTestCase
from urllib.parse import parse_qs, urlsplit

from hummingbot.connector.exchange.robinhood import robinhood_constants as CONSTANTS
from hummingbot.core.web_assistant.connections.data_types import RESTMethod


def iso(seconds_from_now: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds_from_now)).isoformat().replace("+00:00", "Z")


class TestWords(RobinhoodTestCase):
    async def test_the_connector_knows_the_same_paths_and_states(self):
        dialect = RobinhoodDialect
        self.assertEqual(
            [dialect.ACCOUNTS_PATH, dialect.TRADING_PAIRS_PATH, dialect.HOLDINGS_PATH, dialect.QUOTES_PATH,
             dialect.ORDERS_PATH, dialect.CANCEL_PATH],
            [CONSTANTS.ACCOUNTS_PATH_URL, CONSTANTS.TRADING_PAIRS_PATH_URL, CONSTANTS.HOLDINGS_PATH_URL,
             CONSTANTS.BEST_BID_ASK_PATH_URL, CONSTANTS.ORDERS_PATH_URL, CONSTANTS.CANCEL_ORDER_PATH_URL])
        self.assertEqual(
            {"pending": "OPEN", "open": "OPEN", "partially_filled": "PARTIALLY_FILLED", "filled": "FILLED",
             "canceled": "CANCELED", "failed": "FAILED"},
            {word: state.name for word, state in CONSTANTS.ORDER_STATE.items()})
        self.assertEqual(set(dialect.STATES), set(CONSTANTS.ORDER_STATE))

    async def test_an_error_has_the_documented_form(self):
        for status, code, attr in ((400, "validation_error", "non_field_errors"), (403, "client_error", None), (500, "server_error", None)):
            with self.subTest(code):
                self.stand_in.refuse_next(CONSTANTS.ACCOUNTS_PATH_URL, status, code)
                shown_status, answer = await self.say(CONSTANTS.ACCOUNTS_PATH_URL)
                self.assertEqual((status, code), (shown_status, answer["type"]))
                self.assertEqual({"type", "errors"}, set(answer))
                self.assertEqual([attr], [error["attr"] for error in answer["errors"]])
                self.assertIn(self.dialect.key, answer["errors"][0]["detail"])

    async def test_the_documented_error_for_a_wrong_client_order_id(self):
        # DOCUMENTATION EXAMPLE, docs/robinhood/api_docs_page.txt, "Example Error Response"
        example = {"type": "validation_error", "errors": [{"detail": "Must be a valid UUID.", "attr": "client_order_id"}]}
        answer = await self.say(self.orders_path(), data=self.order(client_order_id="FAKE-ID"), method=RESTMethod.POST)
        self.assertEqual((400, example), answer)
        self.assertEqual({}, self.stand_in.orders)

    async def test_a_client_order_id_is_a_text_with_hyphens(self):
        """The shared base makes ids without hyphens if a connector says nothing else, so the stand-in must not take them."""
        good = str(uuid.uuid4())
        for wrong in (good.replace("-", ""), f"{{{good}}}", f"urn:uuid:{good}", f"{good}\n", int("1" * 32)):
            with self.subTest(wrong):
                status, answer = await self.say(
                    self.orders_path(), data=self.order(client_order_id=wrong), method=RESTMethod.POST)
                self.assertEqual((400, "client_order_id"), (status, answer["errors"][0]["attr"]))
        self.assertEqual({}, self.stand_in.orders)
        self.assertEqual(good, (await self.place(client_order_id=good))["client_order_id"])

    async def test_what_the_documentation_does_not_name_is_refused(self):
        order = await self.place()
        for path, method, status in (
            (f"{CONSTANTS.ORDERS_PATH_URL}{order['id']}/?account_number={self.dialect.account}", RESTMethod.GET, 404),
            (CONSTANTS.ACCOUNTS_PATH_URL, RESTMethod.POST, 404),
            (f"{CONSTANTS.ACCOUNTS_PATH_URL}?symbol=BTC-USD", RESTMethod.GET, 400),
            (self.orders_path(limit=1), RESTMethod.GET, 400),
            (CONSTANTS.HOLDINGS_PATH_URL, RESTMethod.GET, 400),
            (f"{CONSTANTS.HOLDINGS_PATH_URL}?account_number=FAKE-ANOTHER", RESTMethod.GET, 403),
        ):
            with self.subTest(path=path, method=method):
                self.assertEqual(status, (await self.say(path, method=method))[0])


class TestAccountPairsAndPrices(RobinhoodTestCase):
    async def test_the_account_and_its_holdings(self):
        self.stand_in.set_balance("USD", 1000, "900.5")
        self.stand_in.set_balance("BTC", "1.5", "1E-7")
        self.stand_in.set_balance("ETH", 3, 2)
        account = (await self.say(CONSTANTS.ACCOUNTS_PATH_URL))[1]["results"][0]
        self.assertEqual(
            (self.dialect.account, "900.5", "USD", "active"),
            (account["account_number"], account["buying_power"], account["buying_power_currency"], account["status"]))
        self.assertEqual(0.0095, account["fee_tier_status"]["fee_ratio"])
        path = f"{CONSTANTS.HOLDINGS_PATH_URL}?account_number={self.dialect.account}"
        holdings = (await self.say(path))[1]["results"]
        self.assertEqual([("BTC", "1.5", "0.0000001"), ("ETH", "3", "2")], [
            (row["asset_code"], row["total_quantity"], row["quantity_available_for_trading"]) for row in holdings])
        self.assertEqual(["ETH"], [row["asset_code"] for row in (await self.say(f"{path}&asset_code=ETH"))[1]["results"]])

    async def test_a_list_goes_on_at_the_address_that_it_names(self):
        first = (await self.say(CONSTANTS.TRADING_PAIRS_PATH_URL))[1]
        self.assertEqual(["BTC-USD", "ETH-USD"], [row["symbol"] for row in first["results"]])
        self.assertIsNone(first["previous"])
        self.assertTrue(first["next"].startswith(f"{self.stand_in.base_url}{CONSTANTS.TRADING_PAIRS_PATH_URL}?"))
        second = (await self.say(first["next"].removeprefix(self.stand_in.base_url)))[1]
        self.assertEqual(["DOGE-USD"], [row["symbol"] for row in second["results"]])
        self.assertIsNone(second["next"])
        self.assertIsNotNone(second["previous"])

    async def test_a_list_keeps_its_query_on_the_next_page(self):
        path = f"{CONSTANTS.TRADING_PAIRS_PATH_URL}?symbol=ETH-USD&symbol=DOGE-USD&limit=1"
        first = (await self.say(path))[1]
        self.assertEqual(["ETH-USD"], [row["symbol"] for row in first["results"]])
        self.assertEqual(["ETH-USD", "DOGE-USD"], parse_qs(urlsplit(first["next"]).query)["symbol"])
        second = (await self.say(first["next"].removeprefix(self.stand_in.base_url)))[1]
        self.assertEqual((["DOGE-USD"], None), ([row["symbol"] for row in second["results"]], second["next"]))

    async def test_a_list_that_lacks_its_rows_looks_complete(self):
        self.stand_in.truncate_next_list(CONSTANTS.TRADING_PAIRS_PATH_URL)
        self.assertEqual(
            (200, {"next": None, "previous": None, "results": []}), await self.say(CONSTANTS.TRADING_PAIRS_PATH_URL))

    async def test_prices_are_numbers_and_an_unknown_pair_spoils_the_request(self):
        self.stand_in.set_quote("BTC-USD", "0.00000012", 101)
        path = f"{CONSTANTS.BEST_BID_ASK_PATH_URL}?symbol=BTC-USD&symbol=ETH-USD"
        self.assertEqual(
            (200, {"results": [{"symbol": "BTC-USD", "bid": 0.00000012, "ask": 101.0}]}), await self.say(path))
        status, answer = await self.say(f"{path}&symbol=NO-USD")
        self.assertEqual((400, "symbol"), (status, answer["errors"][0]["attr"]))


class TestOrders(RobinhoodTestCase):
    async def test_a_new_order(self):
        order = self.order()
        status, answer = await self.say(self.orders_path(), data=order, method=RESTMethod.POST)
        self.assertEqual(201, status)
        self.assertEqual(
            (order["client_order_id"], "BTC-USD", "buy", "limit", "open", self.dialect.account),
            tuple(answer[name] for name in ("client_order_id", "symbol", "side", "type", "state", "account_number")))
        self.assertEqual({"asset_quantity": 0.5, "limit_price": 100.25}, answer["limit_order_config"])
        self.assertEqual((0.0, None, 0.0, []), tuple(
            answer[name] for name in ("filled_asset_quantity", "average_price", "fee_charged", "executions")))
        self.assertEqual(answer["id"], str(uuid.UUID(answer["id"])))
        self.assertAlmostEqual(time.time(), datetime.fromisoformat(answer["created_at"]).timestamp(), delta=30)
        self.assertEqual([answer], await self.shown())

    async def test_a_client_order_id_is_taken_once(self):
        order = await self.place()
        again = self.order(client_order_id=order["client_order_id"], side="sell")
        status, answer = await self.say(self.orders_path(), data=again, method=RESTMethod.POST)
        self.assertEqual((400, "client_order_id"), (status, answer["errors"][0]["attr"]))
        self.assertEqual(["buy"], [row["side"] for row in await self.shown()])

    async def test_only_limit_orders_with_plain_texts_are_taken(self):
        def config(**changes):
            return {"limit_order_config": {"asset_quantity": "0.5", "limit_price": "100.25", **changes}}

        for wrong, attr in (
            ({"type": "market"}, "type"), ({"side": "hold"}, "side"), ({"symbol": "NO-USD"}, "symbol"),
            ({"more": 1}, "more"), (config(asset_quantity=0.5), "asset_quantity"), (config(asset_quantity="1E-3"), "asset_quantity"),
            (config(asset_quantity="0"), "asset_quantity"), (config(asset_quantity="0.000001"), "asset_quantity"),
            (config(limit_price="100.255"), "limit_price"), (config(quote_amount="50"), "quote_amount"),
            (config(time_in_force="ioc"), "time_in_force"),
        ):
            with self.subTest(wrong):
                status, answer = await self.say(self.orders_path(), data=self.order(**wrong), method=RESTMethod.POST)
                self.assertEqual((400, attr), (status, answer["errors"][0]["attr"]))
        self.assertEqual({}, self.stand_in.orders)

    async def test_an_order_has_to_be_within_the_limits_that_the_pair_shows(self):
        pair = (await self.say(CONSTANTS.TRADING_PAIRS_PATH_URL))[1]["results"][0]
        self.assertEqual(("1000", "1"), (pair["max_order_size"], pair["min_order_amount"]))
        for quantity, price, side, is_taken in (
            ("1000", "1", "buy", True), ("1000.00001", "1", "buy", False), ("1001", "1", "sell", False),
            ("0.01", "100", "sell", True), ("0.00999", "100", "sell", False), ("0.00001", "0.01", "buy", False),
        ):
            with self.subTest(quantity=quantity, price=price):
                order = self.order(side=side, limit_order_config={"asset_quantity": quantity, "limit_price": price})
                status, answer = await self.say(self.orders_path(), data=order, method=RESTMethod.POST)
                self.assertEqual(201 if is_taken else 400, status)
                self.assertEqual(is_taken, order["client_order_id"] in self.stand_in.orders)
                if not is_taken:
                    self.assertEqual("asset_quantity", answer["errors"][0]["attr"])

    async def test_a_field_of_another_type_is_an_error_and_not_a_lost_connection(self):
        for body, attr in (
            ([], "non_field_errors"), ("limit", "non_field_errors"), (5, "non_field_errors"), ({}, "type"),
            (self.order(client_order_id=None), "client_order_id"), (self.order(client_order_id=5), "client_order_id"),
            (self.order(client_order_id=[]), "client_order_id"), (self.order(limit_order_config=None), "limit_order_config"),
            (self.order(limit_order_config=[]), "limit_order_config"), (self.order(symbol=None), "symbol"),
            (self.order(symbol={}), "symbol"), (self.order(side=[]), "side"), (self.order(type=None), "type"),
            (self.order(limit_order_config={"asset_quantity": None, "limit_price": "1"}), "asset_quantity"),
            (self.order(limit_order_config={"asset_quantity": "1", "limit_price": []}), "limit_price"),
            (self.order(limit_order_config={"asset_quantity": "1", "limit_price": "1", "time_in_force": {}}), "time_in_force"),
        ):
            with self.subTest(body):
                status, answer = await self.say(self.orders_path(), data=body, method=RESTMethod.POST)
                self.assertEqual((400, "validation_error"), (status, answer["type"]))
                self.assertEqual([attr], [error["attr"] for error in answer["errors"]])
        self.assertEqual({}, self.stand_in.orders)

    async def test_only_the_documented_words_filter_the_list(self):
        order = await self.place()
        self.stand_in.fill(order["client_order_id"], "0.125", 100)
        for name, words in {
            "state": ("partially_filled", "OPEN", "cancelled", ""), "side": ("hold", "BUY"), "type": ("ioc", ""),
        }.items():
            for word in words:
                with self.subTest(name=name, word=word):
                    status, answer = await self.say(self.orders_path(**{name: word}))
                    self.assertEqual((400, name), (status, answer["errors"][0]["attr"]))
        status, answer = await self.say(f"{self.orders_path()}&state=open&state=filled")
        self.assertEqual((400, "state"), (status, answer["errors"][0]["attr"]))
        for name, words in {
            "state": ("open", "canceled", "filled", "failed", "pending"), "side": ("buy", "sell"),
            "type": ("market", "limit", "stop_loss", "stop_limit"),
        }.items():
            for word in words:
                with self.subTest(name=name, word=word):
                    self.assertEqual(200, (await self.say(self.orders_path(**{name: word})))[0])
        self.assertEqual([order["id"]], [row["id"] for row in await self.shown(side="buy", type="limit")])

    async def test_the_list_shows_what_the_query_asks_for(self):
        first = await self.place()
        second = await self.place(symbol="ETH-USD", side="sell")
        third = await self.place()
        await self.say(CONSTANTS.CANCEL_ORDER_PATH_URL.format(id=third["id"]), method=RESTMethod.POST)
        self.stand_in.orders[first["client_order_id"]].created_at -= 600
        self.stand_in.orders[first["client_order_id"]].updated_at -= 500
        for query, expected in (
            ({}, [third, second, first]),
            ({"symbol": "BTC-USD"}, [third, first]),
            ({"side": "sell"}, [second]),
            ({"state": "canceled"}, [third]),
            ({"created_at_start": iso(-300), "created_at_end": iso(300)}, [third, second]),
            ({"created_at_start": iso(-900), "created_at_end": iso(-300)}, [first]),
            ({"updated_at_start": iso(-550)}, [third, second, first]),
            ({"updated_at_start": iso(-450)}, [third, second]),
            ({"updated_at_end": iso(-450)}, [first]),
        ):
            with self.subTest(query):
                self.assertEqual([order["id"] for order in expected], [row["id"] for row in await self.shown(**query)])
        self.assertEqual(400, (await self.say(self.orders_path(created_at_start="yesterday")))[0])

    async def test_no_list_shows_a_hidden_order(self):
        order = await self.place()
        self.stand_in.hide_order(order["client_order_id"])
        self.assertEqual([], await self.shown())
        self.assertEqual("open", self.stand_in.orders[order["client_order_id"]].state)

    async def test_a_cancel_needs_the_exchange_id_of_an_open_order(self):
        order = await self.place()
        status, _ = await self.say(
            CONSTANTS.CANCEL_ORDER_PATH_URL.format(id=order["client_order_id"]), method=RESTMethod.POST)
        self.assertEqual((400, "open"), (status, (await self.shown())[0]["state"]))
        path = CONSTANTS.CANCEL_ORDER_PATH_URL.format(id=order["id"])
        self.assertEqual(400, (await self.say(path, data={}, method=RESTMethod.POST))[0])
        status, answer = await self.say(path, method=RESTMethod.POST)
        self.assertEqual((200, "canceled", order["id"]), (status, answer["state"], answer["id"]))
        self.assertEqual(400, (await self.say(path, method=RESTMethod.POST))[0])

    async def test_fills_are_running_totals(self):
        order = await self.place()
        self.stand_in.fill(order["client_order_id"], "0.125", 100, fee="0.12")
        (row,) = await self.shown()
        self.assertEqual(("partially_filled", 0.125, 100.0, 0.12), tuple(
            row[name] for name in ("state", "filled_asset_quantity", "average_price", "fee_charged")))
        self.stand_in.fill(order["client_order_id"], "0.375", 96, fee="0.34")
        (row,) = await self.shown()
        self.assertEqual(("filled", 0.5, 97.0, 0.46), tuple(
            row[name] for name in ("state", "filled_asset_quantity", "average_price", "fee_charged")))
        self.assertEqual([("0.500", "97")], [(fill["quantity"], fill["effective_price"]) for fill in row["executions"]])
        self.assertEqual(0.0, row["estimated_fee_remaining"])

    async def test_a_fee_that_is_not_known_is_missing_and_not_zero(self):
        order = await self.place()
        self.stand_in.fill(order["client_order_id"], "0.125", 100)
        self.assertNotIn("fee_charged", (await self.shown())[0])

    async def test_an_order_can_end_with_any_word_and_keeps_its_fills(self):
        order = await self.place()
        self.stand_in.fill(order["client_order_id"], "0.125", 100, fee=0)
        self.stand_in.end_order(order["client_order_id"], RobinhoodDialect.FAILED)
        (row,) = await self.shown()
        self.assertEqual(("failed", 0.125, 0.0), (row["state"], row["filled_asset_quantity"], row["fee_charged"]))
