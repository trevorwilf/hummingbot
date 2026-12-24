import asyncio
import json
from typing import Optional
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

from bidict import bidict

from hummingbot.connector.exchange.nonkyc import nonkyc_constants as CONSTANTS, nonkyc_web_utils as web_utils
from hummingbot.connector.exchange.nonkyc.nonkyc_api_user_stream_data_source import NonkycAPIUserStreamDataSource
from hummingbot.connector.exchange.nonkyc.nonkyc_auth import NonkycAuth
from hummingbot.connector.exchange.nonkyc.nonkyc_exchange import NonkycExchange
from hummingbot.connector.time_synchronizer import TimeSynchronizer
from hummingbot.core.web_assistant.connections.data_types import WSJSONRequest
from hummingbot.core.web_assistant.ws_assistant import WSAssistant


class NonkycAPIUserStreamDataSourceTests(IsolatedAsyncioWrapperTestCase):

    level = 0

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.base_asset = "COINALPHA"
        cls.quote_asset = "HBOT"
        cls.trading_pair = f"{cls.base_asset}-{cls.quote_asset}"

    def setUp(self) -> None:
        super().setUp()
        self.log_records = []

        self.time_synchronizer = TimeSynchronizer()
        self.time_synchronizer.add_time_offset_ms_sample(0)

        self.auth = NonkycAuth(
            api_key="testAPIKey",
            secret_key="testSecret",
            time_provider=self.time_synchronizer,
        )

        self.connector = NonkycExchange(
            nonkyc_api_key="testAPIKey",
            nonkyc_api_secret="testSecret",
            trading_pairs=[self.trading_pair],
            trading_required=False,
        )

        self.data_source = NonkycAPIUserStreamDataSource(
            auth=self.auth,
            trading_pairs=[self.trading_pair],
            connector=self.connector,
            api_factory=self.connector._web_assistants_factory,
        )
        self.data_source.logger().setLevel(1)
        self.data_source.logger().addHandler(self)

    def handle(self, record):
        self.log_records.append(record)

    def is_logged(self, log_level: str, message: str) -> bool:
        return any(
            record.levelname == log_level and message in record.getMessage()
            for record in self.log_records
        )

    def _ack_capable_ws(self, sent_messages: list, snapshot: Optional[list] = None) -> AsyncMock:
        """Mock WS whose iter_messages yields a subscribeReports success ack correlated to
        the id of the last sent request (NKC-2: _subscribe_channels now awaits the ack)."""
        mock_ws = AsyncMock(spec=WSAssistant)

        async def capture_send(request):
            sent_messages.append(request.payload)

        mock_ws.send.side_effect = capture_send

        async def ack_iter():
            ack = MagicMock()
            ack.data = {
                "id": sent_messages[-1]["id"],
                "jsonrpc": "2.0",
                "method": CONSTANTS.WS_METHOD_SUBSCRIBE_USER_ORDERS,
                "result": snapshot if snapshot is not None else [],
            }
            yield ack

        mock_ws.iter_messages.return_value = ack_iter()
        return mock_ws

    async def test_subscribe_channels(self):
        sent_messages = []
        mock_ws = self._ack_capable_ws(sent_messages)

        await self.data_source._subscribe_channels(mock_ws)

        self.assertEqual(2, len(sent_messages))
        self.assertEqual(CONSTANTS.WS_METHOD_SUBSCRIBE_USER_ORDERS, sent_messages[0]["method"])
        self.assertEqual(CONSTANTS.WS_METHOD_SUBSCRIBE_USER_BALANCE, sent_messages[1]["method"])

    async def test_auth_response_validated_success(self):
        mock_ws = AsyncMock(spec=WSAssistant)

        # Mock the auth message generation
        auth_payload = self.auth.generate_ws_authentication_message()

        # Create a successful auth response
        success_response = MagicMock()
        success_response.data = {"jsonrpc": "2.0", "result": True, "id": 99}

        async def mock_iter():
            yield success_response

        mock_ws.iter_messages.return_value = mock_iter()
        mock_ws.send = AsyncMock()

        await self.data_source._authenticate_ws_connection(mock_ws)

        self.assertTrue(self.is_logged("INFO", "WebSocket authentication successful"))

    async def test_auth_failure_raises(self):
        mock_ws = AsyncMock(spec=WSAssistant)

        error_response = MagicMock()
        error_response.data = {
            "jsonrpc": "2.0",
            "error": {"code": 1002, "message": "Authorization failed"},
            "id": 99,
        }

        async def mock_iter():
            yield error_response

        mock_ws.iter_messages.return_value = mock_iter()
        mock_ws.send = AsyncMock()

        with self.assertRaises(IOError) as context:
            await self.data_source._authenticate_ws_connection(mock_ws)

        self.assertIn("Authorization failed", str(context.exception))

    async def test_auth_timeout_raises(self):
        """Phase 5B: Auth should timeout if no response received."""
        mock_ws = AsyncMock(spec=WSAssistant)

        # iter_messages yields nothing (simulates timeout scenario)
        async def mock_iter_empty():
            # Sleep longer than the timeout to trigger it
            await asyncio.sleep(30)
            yield  # never reached

        mock_ws.iter_messages.return_value = mock_iter_empty()
        mock_ws.send = AsyncMock()

        with self.assertRaises((IOError, asyncio.TimeoutError)):
            await asyncio.wait_for(
                self.data_source._authenticate_ws_connection(mock_ws),
                timeout=15.0)

    async def test_auth_skips_non_auth_messages(self):
        """Phase 5B: Non-auth WS messages should be skipped during auth."""
        mock_ws = AsyncMock(spec=WSAssistant)

        # First message is a ticker update, second is auth success
        ticker_msg = MagicMock()
        ticker_msg.data = {"jsonrpc": "2.0", "method": "ticker", "params": {"lastPrice": "65000"}}
        auth_msg = MagicMock()
        auth_msg.data = {"jsonrpc": "2.0", "result": True, "id": 99}

        async def mock_iter():
            yield ticker_msg
            yield auth_msg

        mock_ws.iter_messages.return_value = mock_iter()
        mock_ws.send = AsyncMock()

        # Should NOT break on the ticker message, should find the auth response
        await self.data_source._authenticate_ws_connection(mock_ws)
        self.assertTrue(self.is_logged("INFO", "WebSocket authentication successful"))

    async def test_auth_failure_not_retried(self):
        """Phase 5B: Explicit auth failure (wrong keys) should NOT retry."""
        mock_ws = AsyncMock(spec=WSAssistant)

        error_response = MagicMock()
        error_response.data = {
            "jsonrpc": "2.0",
            "error": {"code": 1002, "message": "Authorization failed"},
            "id": 99,
        }

        async def mock_iter():
            yield error_response

        mock_ws.iter_messages.return_value = mock_iter()
        mock_ws.send = AsyncMock()

        with self.assertRaises(IOError) as context:
            await self.data_source._authenticate_ws_connection(mock_ws)

        self.assertIn("Authorization failed", str(context.exception))
        # Should only have sent ONE auth message (no retries for credential failure)
        self.assertEqual(1, mock_ws.send.call_count)

    async def test_a_blocked_key_at_the_login_pauses_the_connector(self):
        """HB-5.2c: after code 1034 nothing that needs the key is sent for five minutes, and that includes the login."""
        now = [1000.0]
        gate = self.connector._request_gate
        gate._clock = lambda: now[0]
        mock_ws = AsyncMock(spec=WSAssistant)
        self.data_source._api_factory = MagicMock()
        self.data_source._api_factory.get_ws_assistant = AsyncMock(return_value=mock_ws)
        answers = [
            {"jsonrpc": "2.0", "error": {"code": 1034, "message": "Some text"}, "id": 99},
            {"jsonrpc": "2.0", "result": True, "id": 99},
        ]

        async def answer_the_login():
            yield MagicMock(data=answers.pop(0))

        mock_ws.iter_messages.side_effect = answer_the_login

        with self.assertRaises(IOError), self.assertLogs(web_utils.__name__, level="ERROR") as logs:
            await self.data_source._connected_websocket_assistant()
        self.assertEqual(1, len(logs.output))
        self.assertTrue(gate.is_key_blocked)
        self.assertEqual(300, gate.seconds_key_blocked)
        self.assertEqual(1, mock_ws.send.await_count)

        waits = []

        async def sleep(seconds):
            waits.append(seconds)
            self.assertEqual(1, mock_ws.send.await_count)  # no login while it waits
            now[0] += seconds
            if len(waits) == 1:
                gate.block_key()  # the answer to a cancellation says once more that the key is blocked

        self.data_source._sleep = sleep
        now[0] += 5
        await self.data_source._connected_websocket_assistant()

        self.assertEqual([295, 300], waits)
        self.assertEqual(2, mock_ws.send.await_count)
        self.assertFalse(gate.is_key_blocked)
        self.assertTrue(self.is_logged("INFO", "The API key is blocked. The next login is tried in 295 seconds."))

    # HB-5.2c: the answer to a cancellation can say at any moment that the key is blocked. Nothing more is sent then. The
    # error ends the connection, and the next one waits for the end of the pause (see above).

    def _block_the_key(self, *_):
        self.connector._request_gate.block_key()

    async def test_no_login_if_the_key_is_blocked_while_connecting(self):
        mock_ws = AsyncMock(spec=WSAssistant)
        mock_ws.connect.side_effect = lambda **_: self._block_the_key()
        self.data_source._api_factory = MagicMock()
        self.data_source._api_factory.get_ws_assistant = AsyncMock(return_value=mock_ws)

        with self.assertRaises(web_utils.RequestNotSentError):
            await self.data_source._connected_websocket_assistant()

        self.assertEqual(1, mock_ws.connect.await_count)
        self.assertEqual(0, mock_ws.send.await_count)

    async def test_no_second_login_if_the_key_is_blocked_after_the_first(self):
        mock_ws = AsyncMock(spec=WSAssistant)

        async def no_answer():
            for message in ():
                yield message

        mock_ws.iter_messages.side_effect = no_answer
        self.data_source._sleep = AsyncMock(side_effect=self._block_the_key)

        with self.assertRaises(web_utils.RequestNotSentError):
            await self.data_source._authenticate_ws_connection(mock_ws)

        self.assertEqual(1, self.data_source._sleep.await_count)
        self.assertEqual(1, mock_ws.send.await_count)

    async def test_no_subscription_once_the_key_is_blocked(self):
        sent_messages = []
        mock_ws = self._ack_capable_ws(sent_messages)

        async def block_and_acknowledge():
            self._block_the_key()
            yield MagicMock(data={"id": sent_messages[-1]["id"], "jsonrpc": "2.0", "result": []})

        mock_ws.iter_messages.return_value = block_and_acknowledge()
        with self.assertRaises(web_utils.RequestNotSentError):
            await self.data_source._subscribe_channels(mock_ws)
        # The exchange has not refused the balances, so they are not given up.
        self.assertEqual([CONSTANTS.WS_METHOD_SUBSCRIBE_USER_ORDERS], [message["method"] for message in sent_messages])
        self.assertFalse(self.is_logged("WARNING", "UNAVAILABLE"))

        with self.assertRaises(web_utils.RequestNotSentError):
            await self.data_source._subscribe_channels(mock_ws)
        self.assertEqual(1, len(sent_messages))

    async def test_another_error_at_the_login_does_not_pause_the_connector(self):
        """HB-5.2c: only the code counts. The text of an error is not read."""
        for error in ({"code": 1002, "message": "1034"}, {"code": 1029, "message": "Too many attempts"},
                      {"message": "code 1034"}):
            with self.subTest(error=error):
                mock_ws = AsyncMock(spec=WSAssistant)

                async def answer_the_login():
                    yield MagicMock(data={"jsonrpc": "2.0", "error": error, "id": 99})

                mock_ws.iter_messages.side_effect = answer_the_login
                with self.assertRaises(IOError):
                    await self.data_source._authenticate_ws_connection(mock_ws)

                self.assertFalse(self.connector._request_gate.is_key_blocked)

    async def test_auth_retries_on_timeout(self):
        """Phase 5B: Transient failures should be retried with backoff."""
        mock_ws = AsyncMock(spec=WSAssistant)
        call_count = 0

        async def mock_iter_then_succeed():
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                # Simulate connection closed
                return
            # Third attempt succeeds
            success = MagicMock()
            success.data = {"jsonrpc": "2.0", "result": True, "id": 99}
            yield success

        mock_ws.iter_messages.side_effect = mock_iter_then_succeed
        mock_ws.send = AsyncMock()

        await self.data_source._authenticate_ws_connection(mock_ws)
        # Should have sent auth message 3 times (2 failures + 1 success)
        self.assertEqual(3, mock_ws.send.call_count)

    async def test_user_stream_interruption_cleanup(self):
        mock_ws = AsyncMock(spec=WSAssistant)
        self.data_source._ws_assistant = mock_ws

        await self.data_source._on_user_stream_interruption(mock_ws)

        mock_ws.disconnect.assert_called_once()
        self.assertIsNone(self.data_source._ws_assistant)

    async def test_balance_ws_disabled_skips_subscription(self):
        """Fix 5: ENABLE_BALANCE_WS=False should skip balance WS subscription."""
        self.connector.ENABLE_BALANCE_WS = False
        sent_messages = []
        mock_ws = self._ack_capable_ws(sent_messages)

        await self.data_source._subscribe_channels(mock_ws)

        # Only the order subscription should be sent, NOT the balance subscription
        self.assertEqual(1, len(sent_messages))
        self.assertEqual(CONSTANTS.WS_METHOD_SUBSCRIBE_USER_ORDERS, sent_messages[0]["method"])
        self.assertTrue(self.is_logged("INFO", "DISABLED by ENABLE_BALANCE_WS flag"))

    async def test_balance_ws_enabled_sends_subscription(self):
        """Fix 5: ENABLE_BALANCE_WS=True (default) should send balance WS subscription."""
        self.connector.ENABLE_BALANCE_WS = True
        sent_messages = []
        mock_ws = self._ack_capable_ws(sent_messages)

        await self.data_source._subscribe_channels(mock_ws)

        # Both orders and balance subscriptions should be sent
        self.assertEqual(2, len(sent_messages))
        self.assertEqual(CONSTANTS.WS_METHOD_SUBSCRIBE_USER_ORDERS, sent_messages[0]["method"])
        self.assertEqual(CONSTANTS.WS_METHOD_SUBSCRIBE_USER_BALANCE, sent_messages[1]["method"])
