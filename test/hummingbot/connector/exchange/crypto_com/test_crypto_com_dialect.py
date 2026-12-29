"""The dialect of the stand-in exchange, asked by the signer of the connector and by requests that are made here."""

import json
import time
import unittest
from test.hummingbot.connector.exchange.crypto_com import crypto_com_dialect
from test.hummingbot.connector.exchange.crypto_com.crypto_com_dialect import CryptoComDialect, CryptoComStandInTestCase
from types import SimpleNamespace

from hummingbot.connector.exchange.crypto_com import crypto_com_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledRefusalError
from hummingbot.core.data_type.in_flight_order import OrderState

CREATE, DETAIL = CONSTANTS.CREATE_ORDER_METHOD, CONSTANTS.ORDER_DETAIL_METHOD
CANCEL, OPEN_ORDERS = CONSTANTS.CANCEL_ORDER_METHOD, CONSTANTS.OPEN_ORDERS_METHOD
PLACE_PATH, ORDER_PATH = CryptoComDialect.PLACE_PATH, CryptoComDialect.ORDER_PATH


class DialectTestCase(CryptoComStandInTestCase):
    def signed(self, method=CREATE, client_order_id="A", parameters=None, **changes):
        """A request with a good signature, whatever else is wrong with it. The dialect signs it and not the connector."""
        envelope = {
            "id": "7", "method": method, "api_key": self.dialect.key, "nonce": str(int(time.time() * 1000)),
            "params": {"client_oid": client_order_id, "instrument_name": "COIN_USD", "side": "BUY", "type": "LIMIT",
                       "price": "100", "quantity": "2", **(parameters or {})},
            **changes}
        return {**envelope, "sig": self.dialect.signature(envelope)}

    async def assert_answer(self, expected, path, envelope):
        status, answer = await self.send_as_it_is(path, envelope)
        self.assertEqual((expected[0], int(expected[1])), (status, answer["code"]))


class TestSignatureCheck(DialectTestCase):
    async def test_a_request_with_a_list_is_verified_and_carried_out(self):
        # The second element is made up. A list of one would not show how the elements are put together.
        answer = await self.place("A", exec_inst=["POST_ONLY", "ANOTHER"])
        self.assertEqual((0, "A"), (answer["code"], answer["result"]["client_oid"]))
        self.assertEqual(["A"], list(self.stand_in.orders))
        request, = self.stand_in.requests
        self.assertEqual(["POST_ONLY", "ANOTHER"], json.loads(request.body)["params"]["exec_inst"])

    async def test_a_request_that_was_changed_after_signing_is_refused(self):
        await self.place("A", exec_inst=["POST_ONLY", "ANOTHER"])
        sent = json.loads(self.stand_in.requests[-1].body)  # signed by the connector
        for name, value in (
            ("params", {**sent["params"], "quantity": "3"}), ("params", {**sent["params"], "exec_inst": ["ANOTHER", "POST_ONLY"]}),
            ("params", {**sent["params"], "more": "1"}), ("params", {}), ("nonce", str(int(sent["nonce"]) + 1)), ("id", "8"),
            ("method", DETAIL), ("api_key", "FAKE-KEY-another-one"), ("sig", "0" * 64), ("sig", None),
        ):
            with self.subTest(name=name, value=value):
                await self.assert_answer(CryptoComDialect.BAD_SIGNATURE, PLACE_PATH, {**sent, name: value})
        # Unchanged its signature is still good. Only the id of the order is taken.
        await self.assert_answer(CryptoComDialect.DUPLICATE_ID, PLACE_PATH, sent)

    async def test_a_request_without_a_part_of_the_envelope_is_refused(self):
        sent = self.signed()
        for name in sent:
            with self.subTest(name=name):
                await self.assert_answer(
                    CryptoComDialect.BAD_SIGNATURE, PLACE_PATH, {key: value for key, value in sent.items() if key != name})
        await self.assert_answer(CryptoComDialect.BAD_SIGNATURE, PLACE_PATH, "no envelope")
        self.assertEqual({}, self.stand_in.orders)

    async def test_a_signature_is_good_for_its_own_method_only(self):
        await self.assert_answer(CryptoComDialect.BAD_SIGNATURE, ORDER_PATH, self.signed(CREATE))

    async def test_a_wrong_secret_is_refused_and_nothing_is_carried_out(self):
        self.dialect.secret = "FAKE-SECRET-another-one"
        with self.assertRaises(PolledRefusalError) as caught:
            await self.place("A")
        self.assertEqual(CryptoComDialect.BAD_SIGNATURE[0], caught.exception.status)
        # The connector does not read the body of such an answer, so the code is looked at here.
        await self.assert_answer(CryptoComDialect.BAD_SIGNATURE, PLACE_PATH, json.loads(self.stand_in.requests[-1].body))
        self.assertEqual({}, self.stand_in.orders)

    async def test_a_nonce_can_be_off_by_60_seconds_and_not_by_more(self):
        now = 1587846358253  # the clock of the stand-in stands still
        self.patch(crypto_com_dialect, "time", SimpleNamespace(time_ns=lambda: now * 1_000_000))
        for milliseconds, is_taken in (
            (-120_000, False), (-60_001, False), (-60_000, True), (-30_000, True), (0, True), (30_000, True), (60_000, True),
            (60_001, False), (120_000, False),
        ):
            with self.subTest(milliseconds=milliseconds):
                await self.assert_answer(
                    (200, "0") if is_taken else CryptoComDialect.INVALID_NONCE, PLACE_PATH,
                    self.signed(client_order_id=f"A{milliseconds}", nonce=str(now + milliseconds)))
                self.assertEqual(is_taken, f"A{milliseconds}" in self.stand_in.orders)

    async def test_an_envelope_that_cannot_be_read_gets_an_answer_too(self):
        """The id of the answer is -1 then, as for a request that has none."""
        sent = self.signed()
        for unreadable in (None, "seven", "", "²", -1, 7.5, True, [], {}, "1" * 20):
            with self.subTest(id=unreadable):
                status, answer = await self.send_as_it_is(PLACE_PATH, {**sent, "id": unreadable})
                self.assertEqual((401, 40101, -1), (status, answer["code"], answer["id"]))
                status, answer = await self.send_as_it_is(PLACE_PATH, self.signed(id=unreadable))
                self.assertEqual((400, 40003, -1), (status, answer["code"], answer["id"]))
        for changes in ({"nonce": "²"}, {"nonce": None}, {"params": []}):
            with self.subTest(changes=changes):
                await self.assert_answer(CryptoComDialect.INVALID_REQUEST, PLACE_PATH, self.signed(**changes))
        self.assertEqual({}, self.stand_in.orders)

    async def test_a_number_that_is_no_text_is_refused_with_a_good_signature(self):
        for envelope in (
            self.signed(parameters={"quantity": 2}), self.signed(parameters={"exec_inst": [1]}), self.signed(id=7),
            self.signed(nonce=int(time.time() * 1000)),
        ):
            with self.subTest(envelope=envelope):
                await self.assert_answer(CryptoComDialect.INVALID_REQUEST, PLACE_PATH, envelope)
        self.assertEqual({}, self.stand_in.orders)


class TestAnswers(DialectTestCase):
    async def test_an_error_repeats_the_request_with_key_and_signature(self):
        """Also one that is refused before its signature is looked at. The signature is then known as a secret, too."""
        sent = self.signed()
        self.stand_in.refuse_next(PLACE_PATH, 500, "50001")
        status, answer = await self.send_as_it_is(PLACE_PATH, sent)
        self.assertEqual((500, 7, CREATE, 50001), (status, answer["id"], answer["method"], answer["code"]))
        self.assertEqual(sent, json.loads(answer["original"]))
        self.assertIn(self.dialect.key, answer["message"])
        self.assertEqual(
            {self.dialect.key, self.dialect.secret, self.dialect.account, sent["sig"]}, set(self.stand_in.secrets()))

    async def test_an_answer_to_no_envelope_has_the_id_and_the_method_of_the_documentation(self):
        _, answer = await self.send_as_it_is(PLACE_PATH, "no envelope")
        self.assertEqual((-1, "ERROR"), (answer["id"], answer["method"]))

    async def test_an_order_that_no_read_shows_is_not_found_with_http_200(self):
        await self.place("A")
        self.assertEqual("ACTIVE", (await self.ask(DETAIL, {"client_oid": "A"}))["result"]["status"])
        self.stand_in.hide_order("A")
        for client_order_id in ("A", "never placed"):
            with self.subTest(client_order_id=client_order_id), self.assertRaises(PolledRefusalError) as caught:
                await self.ask(DETAIL, {"client_oid": client_order_id})
            self.assertEqual((200, CONSTANTS.CRYPTO_COM_NOT_FOUND_CODE), (caught.exception.status, caught.exception.code))
        self.assertEqual(["A"], list(self.stand_in.orders))

    async def test_an_order_is_found_by_either_id_and_shows_its_running_total(self):
        placed = (await self.place("A"))["result"]
        self.stand_in.fill("A", "0.5", 100)
        for parameters in ({"client_oid": "A"}, {"order_id": placed["order_id"]}):
            with self.subTest(parameters=parameters):
                order = (await self.ask(DETAIL, parameters))["result"]
                self.assertEqual(("ACTIVE", "0.5"), (order["status"], order["cumulative_quantity"]))
                self.assertEqual(placed["order_id"], order["order_id"])

    async def test_a_cancel_ends_an_open_order_by_either_id_unless_it_is_only_accepted(self):
        for name, only_accepts in (("client_oid", False), ("order_id", False), ("client_oid", True)):
            with self.subTest(name=name, only_accepts=only_accepts):
                client_order_id = f"A-{name}-{only_accepts}"
                ids = (await self.place(client_order_id))["result"]
                if only_accepts:
                    self.dialect.only_accepts_cancels_of.add(client_order_id)
                self.assertEqual(ids, (await self.ask(CANCEL, {name: ids[name]}))["result"])
                status = (await self.ask(DETAIL, {"client_oid": client_order_id}))["result"]["status"]
                self.assertEqual("ACTIVE" if only_accepts else "CANCELED", status)

    async def test_a_cancel_of_an_order_that_has_ended_or_never_was_is_refused_and_changes_nothing(self):
        await self.place("filled")
        self.stand_in.fill("filled", "2", 100)
        for parameters, expected in (
            ({"client_oid": "filled"}, CryptoComDialect.NO_ACTIVE_ORDER), ({"client_oid": "never"}, CryptoComDialect.NOT_FOUND),
            ({}, CryptoComDialect.MISSING_ARGUMENT),
        ):
            with self.subTest(parameters=parameters), self.assertRaises(PolledRefusalError) as caught:
                await self.ask(CANCEL, parameters)
            self.assertEqual(expected, (caught.exception.status, caught.exception.code))
        self.assertEqual("FILLED", self.stand_in.orders["filled"].state)

    async def test_the_list_of_the_open_orders_has_those_that_are_open_and_shown(self):
        for client_order_id, symbol in (
            ("A", "COIN_USD"), ("B", "OTHER_USD"), ("filled", "COIN_USD"), ("hidden", "COIN_USD"), ("C", "COIN_USD"),
        ):
            await self.place(client_order_id, instrument_name=symbol)
        self.stand_in.fill("filled", "2", 100)
        self.stand_in.fill("C", "0.5", 100)
        self.stand_in.hide_order("hidden")
        for parameters, expected in (
            ({"instrument_name": "COIN_USD"}, ["A", "C"]), ({"instrument_name": "OTHER_USD"}, ["B"]),
            ({"instrument_name": "FAR_USD"}, []), ({}, ["A", "B", "C"]),
        ):
            with self.subTest(parameters=parameters):
                # With a budget of its own, which is for one request per second.
                rows = (await self.ask(OPEN_ORDERS, parameters, self.new_factory()))["result"]["data"]
                self.assertEqual(expected, [row["client_oid"] for row in rows])
        # Each row is what the look at that order shows.
        self.assertEqual(rows[-1], (await self.ask(DETAIL, {"client_oid": "C"}))["result"])

    async def test_a_client_order_id_is_taken_once(self):
        await self.place("A")
        with self.assertRaises(PolledRefusalError) as caught:
            await self.place("A", quantity="1")
        self.assertEqual((400, "204"), (caught.exception.status, caught.exception.code))
        self.assertEqual(2, self.stand_in.orders["A"].amount)

    async def test_an_order_that_lacks_something_or_has_no_plain_number_is_refused(self):
        for parameters, expected in (
            ({"price": "1E-7"}, CryptoComDialect.INVALID_PRICE), ({"quantity": "1E-7"}, CryptoComDialect.INVALID_QUANTITY),
            ({"side": ""}, CryptoComDialect.MISSING_ARGUMENT),
        ):
            with self.subTest(parameters=parameters):
                await self.assert_answer(expected, PLACE_PATH, self.signed(parameters=parameters))
        self.assertEqual({}, self.stand_in.orders)

    async def test_a_method_that_is_not_known_here_says_so_until_a_test_gives_its_result(self):
        with self.assertRaises(PolledRefusalError) as caught:
            await self.ask(CONSTANTS.USER_BALANCE_METHOD)
        self.assertEqual((400, "40002"), (caught.exception.status, caught.exception.code))
        self.dialect.results[CryptoComDialect.BALANCES_PATH] = {"made up": "by this test"}
        await self.assert_answer(
            (200, "0"), CryptoComDialect.BALANCES_PATH, self.signed(CONSTANTS.USER_BALANCE_METHOD))


class TestWhatDialectAndConnectorShare(unittest.TestCase):
    def test_the_paths_are_the_ones_of_the_connector(self):
        for path, method in (
            (PLACE_PATH, CREATE), (ORDER_PATH, DETAIL), (CryptoComDialect.BALANCES_PATH, CONSTANTS.USER_BALANCE_METHOD),
            (CryptoComDialect.TICKERS_PATH, CONSTANTS.TICKERS_METHOD), (CryptoComDialect.CANCEL_PATH, CANCEL),
            (CryptoComDialect.OPEN_ORDERS_PATH, OPEN_ORDERS),
        ):
            with self.subTest(method=method):
                self.assertEqual(f"https://api.crypto.com{path}", f"{CONSTANTS.REST_URL}/{method}")

    def test_the_connector_knows_the_states_of_the_dialect(self):
        self.assertEqual(
            [OrderState.OPEN, OrderState.OPEN, OrderState.FILLED, OrderState.CANCELED],
            [CONSTANTS.ORDER_STATE[state] for state in (
                CryptoComDialect.OPEN, CryptoComDialect.PARTIALLY_FILLED, CryptoComDialect.FILLED, CryptoComDialect.CANCELED)])
