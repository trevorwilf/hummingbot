import asyncio
import json
import re
import time
from typing import Awaitable, Optional
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from unittest.mock import AsyncMock, MagicMock, patch

from aioresponses import aioresponses
from bidict import bidict

from hummingbot.connector.exchange.nonkyc import nonkyc_constants as CONSTANTS, nonkyc_web_utils as web_utils
from hummingbot.connector.exchange.nonkyc.nonkyc_api_order_book_data_source import NonkycAPIOrderBookDataSource
from hummingbot.connector.exchange.nonkyc.nonkyc_exchange import NonkycExchange
from hummingbot.core.data_type.order_book_message import OrderBookMessage, OrderBookMessageType
from hummingbot.core.web_assistant.ws_assistant import WSAssistant


class NonkycAPIOrderBookDataSourceTests(IsolatedAsyncioWrapperTestCase):

    level = 0

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.base_asset = "COINALPHA"
        cls.quote_asset = "HBOT"
        cls.trading_pair = f"{cls.base_asset}-{cls.quote_asset}"
        cls.ex_trading_pair = f"{cls.base_asset}/{cls.quote_asset}"

    def setUp(self) -> None:
        super().setUp()
        self.log_records = []
        self.async_tasks = []

        self.connector = NonkycExchange(
            nonkyc_api_key="test",
            nonkyc_api_secret="test",
            trading_pairs=[self.trading_pair],
            trading_required=False,
        )
        self.connector._set_trading_pair_symbol_map(bidict({self.ex_trading_pair: self.trading_pair}))

        self.data_source = NonkycAPIOrderBookDataSource(
            trading_pairs=[self.trading_pair],
            connector=self.connector,
            api_factory=self.connector._web_assistants_factory,
        )
        self.data_source.logger().setLevel(1)
        self.data_source.logger().addHandler(self)

    def tearDown(self) -> None:
        for task in self.async_tasks:
            task.cancel()
        super().tearDown()

    def handle(self, record):
        self.log_records.append(record)

    def is_logged(self, log_level: str, message: str) -> bool:
        return any(
            record.levelname == log_level and message in record.getMessage()
            for record in self.log_records
        )

    @aioresponses()
    async def test_get_new_order_book_successful(self, mock_api):
        url = web_utils.public_rest_url(path_url=CONSTANTS.MARKET_ORDERBOOK_PATH_URL)
        regex_url = re.compile(f"^{url}".replace(".", r"\.").replace("?", r"\?"))
        response = {
            "marketid": "643bfeeb5e07bba23a98a981",
            "symbol": self.ex_trading_pair,
            "timestamp": 1772169899391,
            "sequence": "6064",
            "bids": [{"price": "67679.55", "quantity": "0.000422"}],
            "asks": [{"price": "67883.06", "quantity": "0.010917"}],
        }
        mock_api.get(regex_url, body=json.dumps(response))

        order_book = await self.data_source.get_new_order_book(self.trading_pair)

        self.assertEqual(6064, order_book.snapshot_uid)

    @aioresponses()
    async def test_listen_for_order_book_diffs(self, mock_api):
        msg_queue = asyncio.Queue()
        raw_message = {
            "jsonrpc": "2.0",
            "method": "updateOrderbook",
            "params": {
                "asks": [{"price": "67883.06", "quantity": "0.010917"}],
                "bids": [{"price": "67679.55", "quantity": "0.000422"}],
                "symbol": self.ex_trading_pair,
                "timestamp": 1772170410000,
                "sequence": 1215882,
            },
        }

        # Set up last sequence so we don't trigger gap detection
        self.data_source._last_sequence[self.trading_pair] = 1215881

        await self.data_source._parse_order_book_diff_message(raw_message, msg_queue)

        self.assertFalse(msg_queue.empty())
        msg: OrderBookMessage = msg_queue.get_nowait()
        self.assertEqual(OrderBookMessageType.DIFF, msg.type)
        self.assertEqual(1215882, msg.update_id)

    @aioresponses()
    async def test_listen_for_order_book_snapshots_from_ws(self, mock_api):
        msg_queue = asyncio.Queue()
        raw_message = {
            "jsonrpc": "2.0",
            "method": "snapshotOrderbook",
            "params": {
                "symbol": self.ex_trading_pair,
                "sequence": 1215881,
                "asks": [{"price": "67883.06", "quantity": "0.010917"}],
                "bids": [{"price": "67679.55", "quantity": "0.000422"}],
            },
        }

        await self.data_source._parse_order_book_snapshot_message(raw_message, msg_queue)

        self.assertFalse(msg_queue.empty())
        msg: OrderBookMessage = msg_queue.get_nowait()
        self.assertEqual(OrderBookMessageType.SNAPSHOT, msg.type)
        self.assertEqual(1215881, msg.update_id)
        # Verify sequence was stored
        self.assertEqual(1215881, self.data_source._last_sequence[self.trading_pair])

    async def test_listen_for_trades_logs_trade_messages(self):
        msg_queue = asyncio.Queue()
        raw_message = {
            "jsonrpc": "2.0",
            "method": "updateTrades",
            "params": {
                "symbol": self.ex_trading_pair,
                "data": [
                    {
                        "id": "69a12a99f65594545010e592",
                        "price": "67799.74",
                        "quantity": "0.020323",
                        "side": "sell",
                        "timestamp": "2026-02-27T05:24:41.018Z",
                        "timestampms": 1772169881018,
                    }
                ],
            },
        }

        await self.data_source._parse_trade_message(raw_message, msg_queue)

        self.assertFalse(msg_queue.empty())
        msg: OrderBookMessage = msg_queue.get_nowait()
        self.assertEqual(OrderBookMessageType.TRADE, msg.type)

    async def test_snapshot_trades_handled(self):
        # snapshotTrades should route to trade queue
        event_message = {
            "jsonrpc": "2.0",
            "method": "snapshotTrades",
            "params": {
                "symbol": self.ex_trading_pair,
                "sequence": "6064",
                "data": [
                    {
                        "id": "69a12a99f65594545010e592",
                        "price": "67799.74",
                        "quantity": "0.020323",
                        "side": "sell",
                        "timestamp": "2026-02-27T05:24:41.018Z",
                        "timestampms": 1772169881018,
                    }
                ],
            },
        }

        channel = self.data_source._channel_originating_message(event_message)
        self.assertEqual(CONSTANTS.TRADE_EVENT_TYPE, channel)

    async def test_sequence_gap_triggers_ws_resubscribe_after_timeout(self):
        """After reorder buffer timeout, gap should send WS unsubscribe + resubscribe."""
        self.data_source._last_sequence[self.trading_pair] = 100
        mock_ws = AsyncMock(spec=WSAssistant)
        self.data_source._ws_assistant = mock_ws

        # Simulate expired reorder buffer
        self.data_source._reorder_buffer[self.trading_pair] = {}
        self.data_source._reorder_timer_start[self.trading_pair] = time.time() - 3.0

        msg_queue = asyncio.Queue()
        await self.data_source._parse_order_book_diff_message(
            self._make_diff_message(105), msg_queue
        )

        # Verify WS send was called (unsubscribe + resubscribe = 2 calls)
        self.assertEqual(2, mock_ws.send.call_count)
        # Verify warning was logged
        self.assertTrue(self.is_logged("WARNING", "ORDERBOOK_REORDER_TIMEOUT"))
        self.assertTrue(self.is_logged("WARNING", "ORDERBOOK_GAP_EVENT"))
        # Verify WS resubscribe info logged
        self.assertTrue(self.is_logged("INFO", "WS resubscribe sent"))
        # WS should NOT have been disconnected
        mock_ws.disconnect.assert_not_called()
        # Resync should be pending (waiting for snapshot)
        self.assertTrue(self.data_source._resync_pending.get(self.trading_pair, False))
        # Sequence should be cleared
        self.assertNotIn(self.trading_pair, self.data_source._last_sequence)

    async def test_duplicate_sequence_skipped(self):
        self.data_source._last_sequence[self.trading_pair] = 100

        msg_queue = asyncio.Queue()
        raw_message = {
            "jsonrpc": "2.0",
            "method": "updateOrderbook",
            "params": {
                "asks": [],
                "bids": [],
                "symbol": self.ex_trading_pair,
                "timestamp": 1772170410000,
                "sequence": 99,
            },
        }

        await self.data_source._parse_order_book_diff_message(raw_message, msg_queue)

        # Should be skipped (duplicate)
        self.assertTrue(msg_queue.empty())

    async def test_unsubscribe_sends_ws_messages(self):
        """Phase 5B: Unsubscribe should send proper WS unsubscribe messages."""
        mock_ws = AsyncMock(spec=WSAssistant)
        self.data_source._ws_assistant = mock_ws

        sent_messages = []
        async def capture_send(request):
            sent_messages.append(request.payload)
        mock_ws.send.side_effect = capture_send

        # Add the trading pair first so remove works
        self.data_source._trading_pairs = [self.trading_pair]

        success = await self.data_source.unsubscribe_from_trading_pair(self.trading_pair)

        self.assertTrue(success)
        self.assertEqual(2, len(sent_messages))
        # Check both unsubscribe messages were sent
        methods = [m["method"] for m in sent_messages]
        self.assertIn(CONSTANTS.WS_METHOD_UNSUBSCRIBE_TRADES, methods)
        self.assertIn(CONSTANTS.WS_METHOD_UNSUBSCRIBE_ORDERBOOK, methods)
        # Check symbol was included
        for msg in sent_messages:
            self.assertEqual(self.ex_trading_pair, msg["params"]["symbol"])

    async def test_parse_trade_message_processes_all_trades(self):
        """Phase 5B: Multiple trades in data array should all be queued."""
        msg_queue = asyncio.Queue()
        raw_message = {
            "jsonrpc": "2.0",
            "method": "snapshotTrades",
            "params": {
                "symbol": self.ex_trading_pair,
                "data": [
                    {
                        "id": "trade1",
                        "price": "67799.74",
                        "quantity": "0.020323",
                        "side": "sell",
                        "timestampms": 1772169881018,
                    },
                    {
                        "id": "trade2",
                        "price": "67800.00",
                        "quantity": "0.010000",
                        "side": "buy",
                        "timestampms": 1772169880000,
                    },
                    {
                        "id": "trade3",
                        "price": "67801.50",
                        "quantity": "0.005000",
                        "side": "sell",
                        "timestampms": 1772169879000,
                    },
                ],
            },
        }

        await self.data_source._parse_trade_message(raw_message, msg_queue)

        # All 3 trades should be in the queue, not just the first one
        self.assertEqual(3, msg_queue.qsize())
        trade_ids = []
        while not msg_queue.empty():
            msg = msg_queue.get_nowait()
            trade_ids.append(msg.content["trade_id"])
        self.assertEqual(["trade1", "trade2", "trade3"], trade_ids)

    # --- Issue 3: Resync robustness tests ---

    def _make_diff_message(self, sequence: int) -> dict:
        """Helper to create a diff message with a given sequence."""
        return {
            "jsonrpc": "2.0",
            "method": "updateOrderbook",
            "params": {
                "asks": [{"price": "67883.06", "quantity": "0.010917"}],
                "bids": [{"price": "67679.55", "quantity": "0.000422"}],
                "symbol": self.ex_trading_pair,
                "timestamp": 1772170410000,
                "sequence": sequence,
            },
        }

    def _setup_snapshot_queue(self) -> asyncio.Queue:
        """Helper to create and register the snapshot message queue."""
        snapshot_queue = asyncio.Queue()
        self.data_source._message_queue[CONSTANTS.SNAPSHOT_EVENT_TYPE] = snapshot_queue
        return snapshot_queue

    async def test_ws_snapshot_clears_resync_pending(self):
        """When a WS snapshot arrives during resync, it should clear the pending flag."""
        self.data_source._resync_pending[self.trading_pair] = True
        self.data_source._resync_pending_since[self.trading_pair] = time.time()
        self.data_source._resync_failure_count[self.trading_pair] = 1

        msg_queue = asyncio.Queue()
        raw_snapshot = {
            "jsonrpc": "2.0",
            "method": "snapshotOrderbook",
            "params": {
                "symbol": self.ex_trading_pair,
                "sequence": 76500,
                "asks": [{"price": "100", "quantity": "1"}],
                "bids": [{"price": "99", "quantity": "1"}],
            },
        }
        await self.data_source._parse_order_book_snapshot_message(raw_snapshot, msg_queue)

        # Resync should be cleared
        self.assertFalse(self.data_source._resync_pending.get(self.trading_pair, False))
        # Sequence should be set from WS snapshot
        self.assertEqual(76500, self.data_source._last_sequence[self.trading_pair])
        # Snapshot should be in queue
        self.assertFalse(msg_queue.empty())

    async def test_ws_resubscribe_sends_unsub_then_resub(self):
        """Gap handler should send WS unsubscribe then resubscribe messages."""
        self.data_source._last_sequence[self.trading_pair] = 100
        mock_ws = AsyncMock(spec=WSAssistant)
        self.data_source._ws_assistant = mock_ws

        await self.data_source._handle_sequence_gap(self.trading_pair, 100, 105)

        # Should have sent 2 WS messages (unsub + resub)
        self.assertEqual(2, mock_ws.send.call_count)
        # Resync should be pending
        self.assertTrue(self.data_source._resync_pending.get(self.trading_pair, False))
        self.assertIn(self.trading_pair, self.data_source._resync_pending_since)

    async def test_duplicate_sequence_is_dropped(self):
        """Messages with sequence <= last seen should be silently dropped."""
        self.data_source._last_sequence[self.trading_pair] = 100
        queue = asyncio.Queue()

        await self.data_source._parse_order_book_diff_message(
            self._make_diff_message(99), queue
        )
        self.assertTrue(queue.empty())

    async def test_consecutive_sequence_is_accepted(self):
        """Messages with sequence == last + 1 should be accepted normally."""
        self.data_source._last_sequence[self.trading_pair] = 100
        queue = asyncio.Queue()

        await self.data_source._parse_order_book_diff_message(
            self._make_diff_message(101), queue
        )
        self.assertFalse(queue.empty())
        self.assertEqual(101, self.data_source._last_sequence[self.trading_pair])

    async def test_replay_production_single_step_gap_buffered(self):
        """
        Replay production pattern: last=3441, incoming=3443 (gap of 1).
        With reorder buffer, 3443 is buffered (waiting for 3442).
        """
        self.data_source._last_sequence[self.trading_pair] = 3441
        mock_ws = AsyncMock(spec=WSAssistant)
        self.data_source._ws_assistant = mock_ws
        msg_queue = asyncio.Queue()

        await self.data_source._parse_order_book_diff_message(
            self._make_diff_message(3443), msg_queue
        )

        # Should be buffered, not yet applied
        self.assertTrue(msg_queue.empty())
        self.assertIn(3443, self.data_source._reorder_buffer.get(self.trading_pair, {}))
        # No WS resubscribe yet — waiting for out-of-order message
        mock_ws.send.assert_not_called()
        mock_ws.disconnect.assert_not_called()

    async def test_ws_interruption_clears_sequence_state(self):
        """WebSocket interruption should clear sequence tracking and increment generation."""
        self.data_source._last_sequence[self.trading_pair] = 100
        gen_before = self.data_source._stream_generation

        await self.data_source._on_order_stream_interruption(None)

        self.assertEqual({}, self.data_source._last_sequence)
        self.assertEqual(gen_before + 1, self.data_source._stream_generation)

    async def test_listen_for_subscriptions_invokes_interruption_cleanup(self):
        """Integration test: base class listen_for_subscriptions() should invoke _on_order_stream_interruption."""
        self.data_source._last_sequence[self.trading_pair] = 100

        mock_ws = AsyncMock(spec=WSAssistant)
        mock_ws.disconnect = AsyncMock()

        with patch.object(self.data_source, "_connected_websocket_assistant",
                         new_callable=AsyncMock, return_value=mock_ws), \
             patch.object(self.data_source, "_subscribe_channels",
                         new_callable=AsyncMock), \
             patch.object(self.data_source, "_process_websocket_messages",
                         new_callable=AsyncMock, side_effect=Exception("Connection lost")):

            task = asyncio.create_task(
                self.data_source.listen_for_subscriptions()
            )
            await asyncio.sleep(0.5)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        self.assertEqual({}, self.data_source._last_sequence)

    async def test_stream_generation_stable_on_ws_resubscribe(self):
        """Stream generation should NOT increment on successful WS resubscribe."""
        mock_ws = AsyncMock(spec=WSAssistant)
        self.data_source._ws_assistant = mock_ws

        self.assertEqual(0, self.data_source._stream_generation)

        # Simulate expired reorder buffer so gap triggers resync
        self.data_source._last_sequence[self.trading_pair] = 100
        self.data_source._reorder_buffer[self.trading_pair] = {}
        self.data_source._reorder_timer_start[self.trading_pair] = time.time() - 3.0

        await self.data_source._parse_order_book_diff_message(
            self._make_diff_message(105), asyncio.Queue()
        )
        # Generation should NOT increment — WS stays connected
        self.assertEqual(0, self.data_source._stream_generation)
        # WS should NOT be disconnected
        mock_ws.disconnect.assert_not_called()

    async def test_queue_drained_on_interruption(self):
        """Stale messages in diff and snapshot queues should be drained on stream interruption."""
        diff_queue = asyncio.Queue()
        snapshot_queue = asyncio.Queue()
        self.data_source._message_queue[CONSTANTS.DIFF_EVENT_TYPE] = diff_queue
        self.data_source._message_queue[CONSTANTS.SNAPSHOT_EVENT_TYPE] = snapshot_queue

        # Put some stale messages
        for i in range(5):
            diff_queue.put_nowait(f"stale_diff_{i}")
        for i in range(3):
            snapshot_queue.put_nowait(f"stale_snapshot_{i}")

        await self.data_source._on_order_stream_interruption(None)

        self.assertTrue(diff_queue.empty())
        self.assertTrue(snapshot_queue.empty())
        self.assertTrue(self.is_logged("INFO", "Drained 5 stale messages"))
        self.assertTrue(self.is_logged("INFO", "Drained 3 stale messages"))

    async def test_stale_diff_rejected_after_generation_change(self):
        """A diff message should be rejected if generation changes (WS resync failure path)."""
        self.data_source._last_sequence[self.trading_pair] = 100
        msg_queue = asyncio.Queue()

        mock_ws = AsyncMock(spec=WSAssistant)
        mock_ws.send = AsyncMock(side_effect=Exception("WS send failed"))
        self.data_source._ws_assistant = mock_ws

        # Force WS resync to fail enough times to trigger WS disconnect
        self.data_source._resync_failure_count[self.trading_pair] = 2  # at max-1

        # Simulate expired reorder buffer so gap triggers resync immediately
        self.data_source._reorder_buffer[self.trading_pair] = {}
        self.data_source._reorder_timer_start[self.trading_pair] = time.time() - 3.0

        await self.data_source._parse_order_book_diff_message(
            self._make_diff_message(105), msg_queue
        )

        # Queue should be empty — the diff after gap detection is not enqueued
        self.assertTrue(msg_queue.empty())
        # Generation was incremented (because resync failed 3 times)
        self.assertEqual(1, self.data_source._stream_generation)

    async def test_generation_tracked_across_interruptions(self):
        """Stream generation should monotonically increase across interruptions."""
        self.assertEqual(0, self.data_source._stream_generation)

        await self.data_source._on_order_stream_interruption(None)
        self.assertEqual(1, self.data_source._stream_generation)

        await self.data_source._on_order_stream_interruption(None)
        self.assertEqual(2, self.data_source._stream_generation)

        # Successful WS resubscribe does NOT increment generation
        mock_ws = AsyncMock(spec=WSAssistant)
        self.data_source._ws_assistant = mock_ws
        self.data_source._last_sequence[self.trading_pair] = 100
        await self.data_source._handle_sequence_gap(self.trading_pair, 100, 105)
        self.assertEqual(2, self.data_source._stream_generation)

    async def test_repeated_resync_failures_disconnect_ws(self):
        """After RESYNC_MAX_FAILURES failed WS resubscribes, WS should be disconnected."""
        mock_ws = AsyncMock(spec=WSAssistant)
        mock_ws.send = AsyncMock(side_effect=Exception("WS send failed"))
        self.data_source._ws_assistant = mock_ws

        # First failure (attempt 1/3) - should NOT disconnect WS
        self.data_source._last_sequence[self.trading_pair] = 100
        await self.data_source._handle_sequence_gap(self.trading_pair, 100, 105)
        mock_ws.disconnect.assert_not_called()
        self.assertEqual(0, self.data_source._stream_generation)
        self.assertEqual(1, self.data_source._resync_failure_count[self.trading_pair])

        # Second failure (attempt 2/3) - should NOT disconnect WS
        self.data_source._last_sequence[self.trading_pair] = 100
        await self.data_source._handle_sequence_gap(self.trading_pair, 100, 105)
        mock_ws.disconnect.assert_not_called()
        self.assertEqual(0, self.data_source._stream_generation)
        self.assertEqual(2, self.data_source._resync_failure_count[self.trading_pair])

        # Third failure (attempt 3/3) - SHOULD disconnect WS
        self.data_source._last_sequence[self.trading_pair] = 100
        await self.data_source._handle_sequence_gap(self.trading_pair, 100, 105)
        mock_ws.disconnect.assert_called_once()
        self.assertEqual(1, self.data_source._stream_generation)
        self.assertEqual(0, self.data_source._resync_failure_count[self.trading_pair])

    async def test_resync_pending_drops_diffs(self):
        """While a REST resync is pending, incoming diffs should be silently dropped."""
        self.data_source._last_sequence[self.trading_pair] = 100
        self.data_source._resync_pending[self.trading_pair] = True
        self.data_source._resync_pending_since[self.trading_pair] = time.time()  # recent — no timeout
        msg_queue = asyncio.Queue()

        await self.data_source._parse_order_book_diff_message(
            self._make_diff_message(101), msg_queue
        )

        # Message should be dropped while resync is pending
        self.assertTrue(msg_queue.empty())

    async def test_interruption_clears_resync_state(self):
        """WS interruption should clear resync pending, pending_since, and failure count."""
        self.data_source._resync_pending[self.trading_pair] = True
        self.data_source._resync_pending_since[self.trading_pair] = time.time()
        self.data_source._resync_failure_count[self.trading_pair] = 2

        await self.data_source._on_order_stream_interruption(None)

        self.assertEqual({}, self.data_source._resync_pending)
        self.assertEqual({}, self.data_source._resync_pending_since)
        self.assertEqual({}, self.data_source._resync_failure_count)
        self.assertEqual({}, self.data_source._last_diff_timestamp)

    # --- Bug 1: Suppress timeout REST snapshot injection ---

    async def test_listen_for_order_book_snapshots_processes_ws_snapshots(self):
        """Override should process WS snapshot messages from the queue."""
        output = asyncio.Queue()
        raw_snapshot = {
            "jsonrpc": "2.0",
            "method": "snapshotOrderbook",
            "params": {
                "symbol": self.ex_trading_pair,
                "sequence": 55000,
                "asks": [{"price": "100", "quantity": "1"}],
                "bids": [{"price": "99", "quantity": "1"}],
            },
        }

        # Put a snapshot in the internal queue
        snapshot_queue = self._setup_snapshot_queue()
        snapshot_queue.put_nowait(raw_snapshot)

        # Start the listener as a task, let it process one message
        task = asyncio.create_task(
            self.data_source.listen_for_order_book_snapshots(asyncio.get_event_loop(), output)
        )
        await asyncio.sleep(0.1)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        # The processed snapshot should be in the output queue
        self.assertFalse(output.empty())
        # Sequence should be set from WS snapshot
        self.assertEqual(55000, self.data_source._last_sequence[self.trading_pair])

    async def test_timeout_rest_snapshot_not_injected(self):
        """Override should NOT call _request_order_book_snapshot even when queue is empty."""
        output = asyncio.Queue()

        with patch.object(self.data_source, '_request_order_book_snapshot',
                          new_callable=AsyncMock) as mock_rest:
            task = asyncio.create_task(
                self.data_source.listen_for_order_book_snapshots(asyncio.get_event_loop(), output)
            )
            await asyncio.sleep(0.5)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

            mock_rest.assert_not_called()

    # --- Reorder buffer tests (replaces GAP_TOLERANCE) ---

    async def test_reorder_buffer_handles_swap(self):
        """Send seq 102, then 101 (after last_seq=100). Both applied in correct order."""
        self.data_source._last_sequence[self.trading_pair] = 100
        mock_ws = AsyncMock(spec=WSAssistant)
        self.data_source._ws_assistant = mock_ws
        msg_queue = asyncio.Queue()

        # 102 arrives first (out of order) — buffered
        await self.data_source._parse_order_book_diff_message(
            self._make_diff_message(102), msg_queue
        )
        # 102 should be buffered, not yet in queue
        self.assertTrue(msg_queue.empty())
        self.assertIn(102, self.data_source._reorder_buffer.get(self.trading_pair, {}))

        # 101 arrives — contiguous with last_seq=100, triggers flush of 102
        await self.data_source._parse_order_book_diff_message(
            self._make_diff_message(101), msg_queue
        )

        # Both should be in queue in correct order
        self.assertEqual(2, msg_queue.qsize())
        msg1 = msg_queue.get_nowait()
        msg2 = msg_queue.get_nowait()
        self.assertEqual(101, msg1.update_id)
        self.assertEqual(102, msg2.update_id)
        self.assertEqual(102, self.data_source._last_sequence[self.trading_pair])
        # No WS resubscribe needed
        mock_ws.send.assert_not_called()

    async def test_reorder_buffer_flushes_on_contiguous(self):
        """Send seq 103, then 101, then 102 (after last_seq=100). All applied in order."""
        self.data_source._last_sequence[self.trading_pair] = 100
        mock_ws = AsyncMock(spec=WSAssistant)
        self.data_source._ws_assistant = mock_ws
        msg_queue = asyncio.Queue()

        # 103 arrives first — buffered
        await self.data_source._parse_order_book_diff_message(
            self._make_diff_message(103), msg_queue
        )
        self.assertTrue(msg_queue.empty())

        # 101 arrives — contiguous, applied immediately, but 102 still missing
        await self.data_source._parse_order_book_diff_message(
            self._make_diff_message(101), msg_queue
        )
        self.assertEqual(1, msg_queue.qsize())
        self.assertEqual(101, self.data_source._last_sequence[self.trading_pair])

        # 102 arrives — contiguous with last_seq=101, flushes 103
        await self.data_source._parse_order_book_diff_message(
            self._make_diff_message(102), msg_queue
        )
        self.assertEqual(3, msg_queue.qsize())
        self.assertEqual(103, self.data_source._last_sequence[self.trading_pair])

    async def test_reorder_buffer_timeout_triggers_resync(self):
        """Buffer timeout should trigger resync when messages are truly lost."""
        self.data_source._last_sequence[self.trading_pair] = 100
        mock_ws = AsyncMock(spec=WSAssistant)
        self.data_source._ws_assistant = mock_ws
        msg_queue = asyncio.Queue()

        # Simulate a buffered message with expired timer
        self.data_source._reorder_buffer[self.trading_pair] = {}
        self.data_source._reorder_timer_start[self.trading_pair] = time.time() - 3.0  # >2s ago

        await self.data_source._parse_order_book_diff_message(
            self._make_diff_message(105), msg_queue
        )

        # Should have triggered resync (WS resubscribe)
        self.assertTrue(msg_queue.empty())
        self.assertEqual(2, mock_ws.send.call_count)
        # Buffer should be cleared
        self.assertNotIn(self.trading_pair, self.data_source._reorder_buffer)

    async def test_stale_duplicate_diff_dropped(self):
        """sequence <= last_seq with no active buffer should be silently dropped."""
        self.data_source._last_sequence[self.trading_pair] = 100
        msg_queue = asyncio.Queue()

        await self.data_source._parse_order_book_diff_message(
            self._make_diff_message(99), msg_queue
        )
        self.assertTrue(msg_queue.empty())

    async def test_contiguous_sequence_applied_immediately(self):
        """sequence == last_seq + 1 should be applied without buffering."""
        self.data_source._last_sequence[self.trading_pair] = 100
        msg_queue = asyncio.Queue()

        await self.data_source._parse_order_book_diff_message(
            self._make_diff_message(101), msg_queue
        )

        self.assertFalse(msg_queue.empty())
        self.assertEqual(101, self.data_source._last_sequence[self.trading_pair])
        # No buffer created
        self.assertNotIn(self.trading_pair, self.data_source._reorder_buffer)

    async def test_reorder_buffer_size_cap(self):
        """Exceeding max buffer size should trigger resync."""
        self.data_source._last_sequence[self.trading_pair] = 100
        mock_ws = AsyncMock(spec=WSAssistant)
        self.data_source._ws_assistant = mock_ws

        # Pre-fill buffer to max size
        self.data_source._reorder_buffer[self.trading_pair] = {
            i: (self._make_diff_message(i), time.time())
            for i in range(102, 102 + self.data_source.REORDER_BUFFER_MAX_SIZE + 1)
        }
        self.data_source._reorder_timer_start[self.trading_pair] = time.time()

        msg_queue = asyncio.Queue()
        # Adding one more should trigger resync
        await self.data_source._parse_order_book_diff_message(
            self._make_diff_message(200), msg_queue
        )

        # WS resubscribe should have been triggered
        self.assertEqual(2, mock_ws.send.call_count)
        # Buffer should be cleared
        self.assertNotIn(self.trading_pair, self.data_source._reorder_buffer)

    async def test_reorder_buffer_cleared_on_interruption(self):
        """_on_order_stream_interruption should clear reorder buffer state."""
        self.data_source._reorder_buffer[self.trading_pair] = {
            102: (self._make_diff_message(102), time.time()),
        }
        self.data_source._reorder_timer_start[self.trading_pair] = time.time()

        await self.data_source._on_order_stream_interruption(None)

        self.assertEqual({}, self.data_source._reorder_buffer)
        self.assertEqual({}, self.data_source._reorder_timer_start)

    async def test_production_replay_out_of_order(self):
        """Replay exact live pattern: last_seq=72270, receive 72272, then 72271, then 72273."""
        self.data_source._last_sequence[self.trading_pair] = 72270
        mock_ws = AsyncMock(spec=WSAssistant)
        self.data_source._ws_assistant = mock_ws
        msg_queue = asyncio.Queue()

        # 72272 arrives first (gap of 1)
        await self.data_source._parse_order_book_diff_message(
            self._make_diff_message(72272), msg_queue
        )
        self.assertTrue(msg_queue.empty())  # buffered

        # 72271 arrives (fills the gap)
        await self.data_source._parse_order_book_diff_message(
            self._make_diff_message(72271), msg_queue
        )
        # Both should be applied: 72271 contiguous, flushes 72272
        self.assertEqual(2, msg_queue.qsize())
        self.assertEqual(72272, self.data_source._last_sequence[self.trading_pair])

        # 72273 arrives (contiguous)
        await self.data_source._parse_order_book_diff_message(
            self._make_diff_message(72273), msg_queue
        )
        self.assertEqual(3, msg_queue.qsize())
        self.assertEqual(72273, self.data_source._last_sequence[self.trading_pair])

        # No WS resubscribe needed — all messages delivered, just reordered
        mock_ws.send.assert_not_called()

    # --- Bug 3: Structured telemetry ---

    async def test_structured_gap_telemetry_logged(self):
        """Gap event log should contain ORDERBOOK_GAP_EVENT prefix and structured fields."""
        self.data_source._last_sequence[self.trading_pair] = 100
        self.data_source._last_diff_timestamp[self.trading_pair] = time.time() - 5.0
        mock_ws = AsyncMock(spec=WSAssistant)
        self.data_source._ws_assistant = mock_ws

        # Simulate expired reorder buffer so gap triggers resync
        self.data_source._reorder_buffer[self.trading_pair] = {}
        self.data_source._reorder_timer_start[self.trading_pair] = time.time() - 3.0

        # Trigger a gap → goes through reorder timeout → _handle_sequence_gap
        await self.data_source._parse_order_book_diff_message(
            self._make_diff_message(110), asyncio.Queue()
        )

        self.assertTrue(self.is_logged("WARNING", "ORDERBOOK_GAP_EVENT"))
        self.assertTrue(self.is_logged("WARNING", "action=ws_resubscribe"))

    async def test_last_diff_timestamp_tracked(self):
        """Accepted diffs should update _last_diff_timestamp."""
        self.data_source._last_sequence[self.trading_pair] = 100
        msg_queue = asyncio.Queue()

        await self.data_source._parse_order_book_diff_message(
            self._make_diff_message(101), msg_queue
        )

        self.assertIn(self.trading_pair, self.data_source._last_diff_timestamp)
        self.assertGreater(self.data_source._last_diff_timestamp[self.trading_pair], 0)

        # Interruption should clear it
        await self.data_source._on_order_stream_interruption(None)
        self.assertEqual({}, self.data_source._last_diff_timestamp)

    # --- HB-5.2c: the first update after a snapshot may skip numbers (upgrade/NONKYC_CONTRACT.md) ---

    def _make_snapshot_message(self, sequence: int) -> dict:
        """The snapshot of the WebSocket. Its sequence is a text, the one of an update is a number."""
        return {
            "jsonrpc": "2.0",
            "method": "snapshotOrderbook",
            "params": {
                "asks": [{"price": "67883.06", "quantity": "0.010917"}],
                "bids": [{"price": "67679.55", "quantity": "0.000422"}],
                "symbol": self.ex_trading_pair,
                "timestamp": 1772170410000,
                "sequence": str(sequence),
            },
        }

    async def _receive(self, *messages: dict) -> list:
        """Processes the messages. Returns the sequences of those that reach the order book, in their order."""
        msg_queue = asyncio.Queue()
        for message in messages:
            if message["method"] == CONSTANTS.SNAPSHOT_EVENT_TYPE:
                await self.data_source._parse_order_book_snapshot_message(message, msg_queue)
            else:
                await self.data_source._parse_order_book_diff_message(message, msg_queue)
        return [msg_queue.get_nowait().update_id for _ in range(msg_queue.qsize())]

    async def test_the_first_update_after_a_snapshot_may_skip_numbers(self):
        mock_ws = AsyncMock(spec=WSAssistant)
        self.data_source._ws_assistant = mock_ws

        accepted = await self._receive(
            self._make_snapshot_message(100), self._make_diff_message(105), self._make_diff_message(106))

        self.assertEqual([100, 105, 106], accepted)
        self.assertNotIn(self.trading_pair, self.data_source._reorder_buffer)
        mock_ws.send.assert_not_called()

    async def test_after_the_first_update_a_gap_is_a_gap(self):
        mock_ws = AsyncMock(spec=WSAssistant)
        self.data_source._ws_assistant = mock_ws
        for first_update in (101, 105):
            with self.subTest(first_update=first_update):
                accepted = await self._receive(
                    self._make_snapshot_message(100), self._make_diff_message(first_update),
                    self._make_diff_message(first_update + 2))

                # The update after the gap waits in the reorder buffer for the missing one.
                self.assertEqual([100, first_update], accepted)
                self.assertEqual([first_update + 2], list(self.data_source._reorder_buffer[self.trading_pair]))
                accepted = await self._receive(self._make_diff_message(first_update + 1))
                self.assertEqual([first_update + 1, first_update + 2], accepted)
                mock_ws.send.assert_not_called()

        # If it does not come, the order book is subscribed again.
        self.assertEqual([], await self._receive(self._make_diff_message(110)))
        self.data_source._reorder_timer_start[self.trading_pair] = time.time() - 3.0
        self.assertEqual([], await self._receive(self._make_diff_message(111)))
        self.assertEqual(2, mock_ws.send.call_count)
        self.assertTrue(self.is_logged("WARNING", "ORDERBOOK_GAP_EVENT"))

    async def test_an_update_from_before_the_snapshot_is_not_the_first_one(self):
        accepted = await self._receive(
            self._make_snapshot_message(100), self._make_diff_message(99), self._make_diff_message(100),
            self._make_diff_message(104), self._make_diff_message(106))

        self.assertEqual([100, 104], accepted)
        self.assertEqual([106], list(self.data_source._reorder_buffer[self.trading_pair]))

    async def test_the_first_update_after_the_snapshot_of_a_resync_may_skip_numbers_too(self):
        self.data_source._ws_assistant = AsyncMock(spec=WSAssistant)
        await self._receive(self._make_snapshot_message(100))
        await self.data_source._handle_sequence_gap(self.trading_pair, 100, 105)
        self.assertEqual([], await self._receive(self._make_diff_message(106)))  # the new snapshot is awaited

        accepted = await self._receive(
            self._make_snapshot_message(200), self._make_diff_message(207), self._make_diff_message(209))

        self.assertEqual([200, 207], accepted)
        self.assertEqual([209], list(self.data_source._reorder_buffer[self.trading_pair]))

    async def test_updates_that_wait_when_a_snapshot_comes_keep_their_order(self):
        # A number that seems to be skipped after the snapshot can be one that waits in the buffer.
        accepted = await self._receive(
            self._make_snapshot_message(100), self._make_diff_message(101), self._make_diff_message(104),
            self._make_snapshot_message(102), self._make_diff_message(105), self._make_diff_message(103))

        self.assertEqual([100, 101, 102, 103, 104, 105], accepted)

    async def test_updates_that_a_snapshot_has_already_do_not_wait_any_longer(self):
        # Only the number 103 waits, and the snapshot has it. So the next update is the first one and may skip numbers.
        mock_ws = AsyncMock(spec=WSAssistant)
        self.data_source._ws_assistant = mock_ws
        accepted = await self._receive(
            self._make_snapshot_message(100), self._make_diff_message(101), self._make_diff_message(103))
        self.assertEqual([100, 101], accepted)
        self.data_source._reorder_timer_start[self.trading_pair] = time.time() - 3.0

        accepted = await self._receive(
            self._make_snapshot_message(104), self._make_diff_message(108), self._make_diff_message(109))

        self.assertEqual([104, 108, 109], accepted)
        self.assertNotIn(self.trading_pair, self.data_source._reorder_buffer)
        self.assertNotIn(self.trading_pair, self.data_source._reorder_timer_start)
        mock_ws.send.assert_not_called()

    async def test_an_interruption_ends_the_wait_for_the_first_update(self):
        await self._receive(self._make_snapshot_message(100))

        await self.data_source._on_order_stream_interruption(None)

        self.assertEqual(set(), self.data_source._awaiting_first_update)

    # --- HB-5.2c: while the exchange has blocked the API key (code 1034) this stream sends nothing either ---

    def _connect_a_stream(self) -> AsyncMock:
        self.data_source._ws_assistant = AsyncMock(spec=WSAssistant)
        return self.data_source._ws_assistant

    def _stop_the_clock_of_the_gate(self) -> list:
        """Returns the time, in a list so that a test can change it."""
        now = [1000.0]
        self.connector._request_gate._clock = lambda: now[0]
        return now

    def _block_the_key(self, *_):
        self.connector._request_gate.block_key()

    async def test_no_connection_while_the_key_is_blocked(self):
        now = self._stop_the_clock_of_the_gate()
        mock_ws = AsyncMock(spec=WSAssistant)
        self.data_source._api_factory = MagicMock()
        self.data_source._api_factory.get_ws_assistant = AsyncMock(return_value=mock_ws)
        waits = []

        async def sleep(seconds):
            waits.append(seconds)
            self.assertEqual(0, mock_ws.connect.await_count)
            now[0] += seconds
            if len(waits) == 1:
                self._block_the_key()  # the answer to a cancellation says once more that the key is blocked

        self.data_source._sleep = sleep
        self._block_the_key()
        now[0] += 5
        self.assertIs(mock_ws, await self.data_source._connected_websocket_assistant())

        self.assertEqual([295, 300], waits)
        self.assertEqual(1, mock_ws.connect.await_count)

    async def test_no_subscription_once_the_key_is_blocked(self):
        mock_ws = AsyncMock(spec=WSAssistant)
        mock_ws.send.side_effect = self._block_the_key

        with self.assertRaises(web_utils.RequestNotSentError):
            await self.data_source._subscribe_channels(mock_ws)

        self.assertEqual(1, mock_ws.send.await_count)

    async def test_a_gap_waits_for_the_end_of_the_pause(self):
        now = self._stop_the_clock_of_the_gate()
        mock_ws = self._connect_a_stream()
        await self._receive(self._make_snapshot_message(100), self._make_diff_message(101))
        self._block_the_key()

        self.assertEqual([], await self._receive(self._make_diff_message(103)))
        self.data_source._reorder_timer_start[self.trading_pair] = time.time() - 3.0
        self.assertEqual([], await self._receive(*(self._make_diff_message(number) for number in range(104, 300))))

        size = self.data_source.REORDER_BUFFER_MAX_SIZE
        self.assertEqual(list(range(103, 103 + size)), list(self.data_source._reorder_buffer[self.trading_pair]))
        mock_ws.send.assert_not_called()
        mock_ws.disconnect.assert_not_called()
        self.assertFalse(self.is_logged("WARNING", "ORDERBOOK"))

        # The first update after the pause has the order book subscribed again.
        now[0] += 300
        self.assertEqual([], await self._receive(self._make_diff_message(500)))
        self.assertEqual([CONSTANTS.WS_METHOD_UNSUBSCRIBE_ORDERBOOK, CONSTANTS.WS_METHOD_SUBSCRIBE_ORDERBOOK],
                         [call.args[0].payload["method"] for call in mock_ws.send.await_args_list])
        self.assertEqual(
            [600, 605], await self._receive(self._make_snapshot_message(600), self._make_diff_message(605)))

    async def test_the_missing_update_can_come_during_the_pause(self):
        mock_ws = self._connect_a_stream()
        await self._receive(self._make_snapshot_message(100), self._make_diff_message(101))
        self._block_the_key()
        self.assertEqual([], await self._receive(self._make_diff_message(103)))
        self.data_source._reorder_timer_start[self.trading_pair] = time.time() - 3.0

        accepted = await self._receive(self._make_diff_message(102), self._make_diff_message(104))

        self.assertEqual([102, 103, 104], accepted)
        self.assertNotIn(self.trading_pair, self.data_source._reorder_buffer)
        mock_ws.send.assert_not_called()

    async def test_the_key_is_blocked_between_the_two_messages_of_a_resync(self):
        # Without its subscription the order book would stand still, and no update would show that.
        mock_ws = self._connect_a_stream()
        mock_ws.send.side_effect = self._block_the_key

        await self.data_source._handle_sequence_gap(self.trading_pair, 100, 105)

        self.assertEqual(1, mock_ws.send.await_count)
        mock_ws.disconnect.assert_awaited_once()
        self.assertEqual(1, self.data_source._stream_generation)
        self.assertFalse(self.data_source._resync_pending[self.trading_pair])

    async def test_no_pair_is_added_or_removed_while_the_key_is_blocked(self):
        mock_ws = self._connect_a_stream()
        self._block_the_key()

        self.assertFalse(await self.data_source.subscribe_to_trading_pair(self.trading_pair))
        self.assertFalse(await self.data_source.unsubscribe_from_trading_pair(self.trading_pair))

        mock_ws.send.assert_not_called()
        self.assertEqual([self.trading_pair], self.data_source._trading_pairs)
        self.assertTrue(self.is_logged("WARNING", f"Cannot subscribe to {self.trading_pair}"))
        self.assertTrue(self.is_logged("WARNING", f"Cannot unsubscribe from {self.trading_pair}"))
