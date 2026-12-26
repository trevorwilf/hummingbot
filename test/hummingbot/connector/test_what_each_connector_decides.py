"""Two things that this fork has changed for NonKYC, MEXC and Kraken, and that each other connector decides for itself: which errors
count towards losing an order, and whether aiohttp sends pings."""
import ast
import asyncio
import re
import unittest
from decimal import Decimal
from pathlib import Path
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from hummingbot.connector.exchange.kraken.kraken_exchange import KrakenExchange
from hummingbot.connector.exchange.mexc.mexc_exchange import MexcExchange
from hummingbot.connector.exchange.nonkyc.nonkyc_exchange import NonkycExchange
from hummingbot.connector.exchange_py_base import ExchangePyBase
from hummingbot.core.data_type.in_flight_order import OrderState, OrderUpdate

CONNECTORS = Path(__file__).resolve().parents[3] / "hummingbot" / "connector"
OWN_CONNECTORS = (NonkycExchange, MexcExchange, KrakenExchange)


class TestWhichErrorsCountTowardsLosingAnOrder(IsolatedAsyncioWrapperTestCase):
    async def count(self, error, exchange_order_id="E1", recognizes=True, only_not_found=False, still_tracked=True):
        connector = MagicMock(RECOGNIZES_NOT_FOUND_ORDERS=recognizes, ONLY_NOT_FOUND_LOSES_AN_ORDER=only_not_found)
        connector._is_order_not_found_during_status_update_error = lambda status_update_exception: "gone" in str(status_update_exception)
        connector._order_tracker.process_order_not_found = AsyncMock()
        order = SimpleNamespace(client_order_id="O1", exchange_order_id=exchange_order_id, amount=Decimal(1))
        connector._order_tracker.fetch_tracked_order.return_value = order if still_tracked else None
        await ExchangePyBase._handle_update_error_for_active_order(connector, order, error)
        return connector._order_tracker.process_order_not_found.await_count

    async def test_the_answer_not_found_always_counts(self):
        for recognizes in (True, False):
            for only_not_found in (True, False):
                self.assertEqual(1, await self.count(IOError("gone"), recognizes=recognizes, only_not_found=only_not_found))

    async def test_an_order_that_can_still_rest_on_the_exchange_is_not_lost_by_a_connection_that_fails(self):
        for error in (asyncio.TimeoutError(), ConnectionResetError(), IOError("HTTP status is 500")):
            self.assertEqual(0, await self.count(error))

    async def test_an_order_that_never_got_its_id_does_not_stay_forever(self):
        self.assertEqual(1, await self.count(asyncio.TimeoutError(), exchange_order_id=None))

    async def test_without_a_way_to_recognize_not_found_each_error_counts(self):
        self.assertEqual(1, await self.count(IOError("HTTP status is 404"), recognizes=False))

    async def test_an_order_that_was_lost_during_the_request_is_not_forgotten(self):
        self.assertEqual(0, await self.count(asyncio.TimeoutError(), recognizes=False, still_tracked=False))

    async def test_a_connector_can_insist_on_not_found(self):
        self.assertEqual(0, await self.count(asyncio.TimeoutError(), exchange_order_id=None, only_not_found=True))
        for connector in OWN_CONNECTORS:
            self.assertTrue(connector.ONLY_NOT_FOUND_LOSES_AN_ORDER, connector.__name__)


class TestWhatEachConnectorSays(unittest.TestCase):
    @staticmethod
    def classes():
        """Each class of a connector with the method that recognizes "not found": name, whether it always says no, its own constant."""
        for path in sorted(CONNECTORS.glob("**/*.py")):
            source = path.read_text(encoding="utf-8")
            if "_is_order_not_found_during_status_update_error" not in source or path.name == "exchange_py_base.py":
                continue
            for node in ast.walk(ast.parse(source)):
                if not isinstance(node, ast.ClassDef):
                    continue
                says_no, constant = None, True
                for part in node.body:
                    if isinstance(part, ast.FunctionDef) and part.name == "_is_order_not_found_during_status_update_error":
                        code = [line for line in part.body if not (isinstance(line, ast.Expr) and isinstance(line.value, ast.Constant))]
                        says_no = (len(code) == 1 and isinstance(code[0], ast.Return) and isinstance(code[0].value, ast.Constant)
                                   and code[0].value.value is False)
                    if isinstance(part, ast.Assign) and part.targets[0].id == "RECOGNIZES_NOT_FOUND_ORDERS":
                        constant = part.value.value
                if says_no is not None:
                    yield node.name, says_no, constant

    def test_a_connector_that_never_recognizes_not_found_says_so(self):
        classes = list(self.classes())
        self.assertGreater(len(classes), 40)
        self.assertGreater(sum(says_no for _, says_no, _ in classes), 5)
        for name, says_no, constant in classes:
            with self.subTest(connector=name):
                self.assertEqual(not says_no, constant)

    def test_the_connectors_of_this_fork_get_no_pings_of_aiohttp(self):
        for exchange in ("nonkyc", "mexc", "kraken"):
            for path in (CONNECTORS / "exchange" / exchange).glob("*_data_source.py"):
                with self.subTest(file=path.name):
                    self.assertEqual(["None"], re.findall(r"ping_timeout=([\w.]+)", path.read_text(encoding="utf-8")))

    def test_an_order_update_shows_the_fields_of_this_fork_only_if_they_are_set(self):
        update = OrderUpdate(trading_pair="A-B", update_timestamp=1.0, new_state=OrderState.OPEN)
        self.assertEqual("OrderUpdate(trading_pair='A-B', update_timestamp=1.0, new_state=<OrderState.OPEN: 1>, client_order_id=None, "
                         "exchange_order_id=None, misc_updates=None)", repr(update))
        self.assertTrue(repr(update._replace(source_channel="ws")).endswith("misc_updates=None, source_channel='ws')"))
