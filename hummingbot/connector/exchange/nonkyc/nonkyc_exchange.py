import asyncio
import json
import logging
import math
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import aiohttp
from async_timeout import timeout
from bidict import ValueDuplicationError, bidict
from sqlalchemy.exc import SQLAlchemyError

from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.connector.constants import s_decimal_NaN
from hummingbot.connector.exchange.nonkyc import (
    nonkyc_constants as CONSTANTS,
    nonkyc_utils,
    nonkyc_web_utils as web_utils,
)
from hummingbot.connector.exchange.nonkyc.nonkyc_api_order_book_data_source import NonkycAPIOrderBookDataSource
from hummingbot.connector.exchange.nonkyc.nonkyc_api_user_stream_data_source import NonkycAPIUserStreamDataSource
from hummingbot.connector.exchange.nonkyc.nonkyc_auth import NonkycAuth
from hummingbot.connector.exchange_py_base import ExchangePyBase
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.connector.utils import TradeFillOrderDetails, combine_to_hb_trading_pair, split_hb_trading_pair
from hummingbot.core.data_type.cancellation_result import CancellationResult
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate, TradeUpdate
from hummingbot.core.data_type.order_book_tracker_data_source import OrderBookTrackerDataSource
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, DeductedFromReturnsTradeFee, TokenAmount, TradeFeeBase
from hummingbot.core.data_type.user_stream_tracker_data_source import UserStreamTrackerDataSource
from hummingbot.core.event.events import MarketEvent, OrderFilledEvent
from hummingbot.core.utils.async_utils import safe_ensure_future, safe_gather
from hummingbot.core.web_assistant.connections.data_types import RESTMethod
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory


@dataclass
class _TradeHistoryWalk:
    """A walk through /account/trades, from the newest trade back to `since_ms`. The start stays the same for the whole
    walk, so a trade that arrives meanwhile only pushes the others further down: rows can repeat, none is skipped."""
    since_ms: int
    watermark: float  # where the watermark goes once the walk is complete
    skip: int = 0
    is_complete: bool = False
    names_every_order: bool = True  # False once a row does not say which order it belongs to


@dataclass
class _Misses:
    """How often in a row the exchange did not find an order, see _handle_order_not_found. Any sign of the order, and any
    request for it that fails, removes this."""
    count: int = 0
    first: float = 0.0  # when the first of them began
    not_before: float = 0.0  # none counts before this time
    trades_read: bool = False  # whether the last complete bulk poll since the first of them has named every order


@dataclass
class _CreationHold:
    """What an order holds of the balance, from the moment it is sent until the outcome of its creation is known."""
    asset: str
    amount: Decimal  # with the fee, as it was when the order was sent, or what its fills have cost if that is more
    # The number of the last balance request that was sent before the outcome was known, None until it is known.
    settled_at: Optional[int] = None
    has_ended: bool = False  # the balance in use has it already, and what the fills of the order cost, too

    def spent(self, order: InFlightOrder) -> Decimal:
        """What the recorded fills of the order have cost of this asset, with the fees that were paid in it."""
        spent = Decimal("0")
        for fill in order.order_fills.values():
            spent += fill.fill_base_amount if order.trade_type is TradeType.SELL else fill.fill_quote_amount
            spent += sum((fee.amount for fee in fill.fee.flat_fees if fee.token == self.asset), Decimal("0"))
        return spent


# Errors of a request that was never sent: there was no connection to send it on, or it was held back here.
_NOT_SENT_ERRORS = (
    aiohttp.ClientConnectorError,
    getattr(aiohttp, "ConnectionTimeoutError", aiohttp.ClientConnectorError),  # since aiohttp 3.10
    ConnectionRefusedError,
    web_utils.RequestNotSentError,
)


class _NonkycOrderTracker(ClientOrderTracker):
    """An order that has ended stays ended. The answer to its creation, or to a status request that was sent before the
    end, can come later and call it open. Without this check the order would then be open for whoever holds it, and
    nobody would ask for its state any more."""

    def process_order_update(self, order_update: OrderUpdate):
        return safe_ensure_future(self._process_and_save(order_update))

    async def _process_and_save(self, order_update: OrderUpdate):
        """An order is saved before it is sent, and the recorder saves the state again only when an order was created. A
        FAILED one that is still in the saved state would come back as a lost order after a restart, and one that ended
        before it was created as an open order."""
        order = self.all_updatable_orders.get(order_update.client_order_id)
        was_created = order is not None and order.current_state != OrderState.PENDING_CREATE
        await self._process_order_update(order_update)
        if (order is not None and order.client_order_id not in self.all_updatable_orders
                and (order.is_failure or not was_created)):
            self._connector._save_tracking_states(
                f"Order {order.client_order_id} has ended, but that could not be saved. After a restart it is asked for "
                f"again")

    async def _process_order_update(self, order_update: OrderUpdate):
        final_states = (OrderState.FILLED, OrderState.CANCELED, OrderState.FAILED)
        order = self.fetch_cached_order(order_update.client_order_id)
        if order is None or order.current_state not in final_states or order_update.new_state in final_states:
            if order_update.new_state in final_states:
                self._report_creation(order_update.client_order_id)
            await super()._process_order_update(order_update)
        elif order.exchange_order_id is None and order_update.exchange_order_id is not None:
            order.update_exchange_order_id(order_update.exchange_order_id)  # a late trade names only this id

    def process_trade_update(self, trade_update: TradeUpdate):
        self._report_creation(trade_update.client_order_id)
        super().process_trade_update(trade_update)

    def _trigger_order_fills(self, tracked_order: InFlightOrder, **kwargs):
        self._connector._extend_creation_hold(tracked_order)  # before anybody hears of the fill
        super()._trigger_order_fills(tracked_order=tracked_order, **kwargs)

    def _report_creation(self, client_order_id: str):
        """Reports an order as created before its first fill and before its end. The exchange can name an order whose
        creation is not answered yet, or was not before a restart. The base class reports it only with an update that
        comes after the fill, and never if the order was cancelled or has failed by then. The recorder would have a fill
        without its order then, and nothing about the end."""
        order = self.fetch_tracked_order(client_order_id)
        if (order is None or order.current_state != OrderState.PENDING_CREATE
                or order.exchange_order_id in self._connector._NO_EXCHANGE_ORDER_ID):
            return
        # The status "Suspended" puts an order back to PENDING_CREATE, but it is not created twice. After a restart the
        # recorder has told the connector the exchange ids of its orders.
        if order.processed_by_exchange_event.is_set() or order.exchange_order_id in self._connector._exchange_order_ids:
            return
        order.update_with_order_update(OrderUpdate(
            client_order_id=client_order_id, trading_pair=order.trading_pair,
            update_timestamp=order.last_update_timestamp, new_state=OrderState.OPEN))
        self._trigger_order_creation(order, OrderState.PENDING_CREATE, OrderState.OPEN)


class NonkycExchange(ExchangePyBase):
    ONLY_NOT_FOUND_LOSES_AN_ORDER = True
    UPDATE_ORDER_STATUS_MIN_INTERVAL = 10.0
    # Cap of the persisted processed-trade-id dedupe set (FIFO eviction of the oldest ids).
    _PROCESSED_TRADE_IDS_MAX = 5000
    # Reserved key under which the dedupe set is persisted inside tracking_states.
    _PROCESSED_TRADE_IDS_STATE_KEY = "__nonkyc_processed_trade_ids__"
    # The fill watermark is saved as an entry of that list and not under a key of its own: builds without it hand every
    # other key to the order tracker, which fails on anything but an order. In the list they take it for a trade id.
    _FILLS_WATERMARK_STATE_PREFIX = "fills-watermark:"
    # What an order of unknown outcome holds is saved with the order itself. Builds without it ignore the entry.
    _CREATION_HOLD_STATE_KEY = "nonkyc_creation_hold"
    # The recorder keeps the numbers of a fill in 64 bits, prices and quantities with six decimals. It cannot save a
    # larger one, and the fill is lost then. As a time in milliseconds this is the year 2262.
    _MAX_RECORDED_NUMBER = Decimal(2 ** 63 - 1) / 10 ** 6
    _FINAL_ORDER_STATES = (OrderState.FILLED, OrderState.CANCELED, OrderState.FAILED)
    ENABLE_BALANCE_WS = True  # subscribeBalances/currentBalances/balanceUpdate. Auto-disables if no response within 60s.
                               # unsubscribeBalances does NOT exist (404). Do not attempt to unsubscribe.
    # Sentinel stored as exchange_order_id when nobody can say whether createorder has placed the order (it may
    # exist server-side). It is never a real NonKYC id and must never be sent to the API as one.
    UNKNOWN_EXCHANGE_ORDER_ID = "UNKNOWN"
    _NO_EXCHANGE_ORDER_ID = (None, "", UNKNOWN_EXCHANGE_ORDER_ID)
    # NKC-9: unknown status strings coerce to OPEN (fail-open on state) but must be loud in logs.
    _UNKNOWN_STATUS_WARN_INTERVAL_S = 30.0
    # Seconds for a cancellation, and as many again for the question what became of the order.
    _CANCEL_REQUEST_TIMEOUT = 15.0
    # After a reconnect: the seconds that one attempt to settle the balances or the orders can take, the first and the
    # longest pause before the next attempt, and after how many seconds the log has an error.
    _SETTLE_ATTEMPT_TIMEOUT = 30.0
    _SETTLE_FIRST_PAUSE = 2.0
    _SETTLE_MAX_PAUSE = 30.0
    _SETTLE_ERROR_AFTER = 60.0

    web_utils = web_utils

    def __init__(self,
                 nonkyc_api_key: str,
                 nonkyc_api_secret: str,
                 balance_asset_limit: Optional[Dict[str, Dict[str, Decimal]]] = None,
                 rate_limits_share_pct: Decimal = Decimal("100"),
                 trading_pairs: Optional[List[str]] = None,
                 trading_required: bool = True,
                 domain: str = CONSTANTS.DEFAULT_DOMAIN,
                 cancel_exchange_orphans: bool = False,
                 allow_market_buys: bool = False,
                 ):
        """
        :param cancel_exchange_orphans: the orphan mode, see cancel_all. It cancels every order on the account in the
            markets concerned, also those of other bots and of people.
        :param allow_market_buys: sends market buys too. They are refused otherwise, because nobody has verified whether
            the exchange takes their quantity in the base or in the quote asset (upgrade/NONKYC_CONTRACT.md).
        """
        self.api_key = nonkyc_api_key
        self.secret_key = nonkyc_api_secret
        self._domain = domain
        self._trading_required = trading_required
        self._trading_pairs = trading_pairs
        self._cancel_exchange_orphans = cancel_exchange_orphans
        self._allow_market_buys = allow_market_buys
        # Watermark of the bulk fill poll, in seconds: every trade up to here was applied or set aside. Zero means that
        # there is none yet. Saved with the tracking state.
        self._last_trades_poll_nonkyc_timestamp = 0.0
        # Local time of the last bulk fill poll that read everything it wanted.
        self._last_fills_poll_timestamp: float = 0.0
        # True until the first bulk fill poll after a start is complete. Until then it looks back further.
        self._fill_recovery_pending: bool = True
        # A bulk fill poll that has reached the page bound of a cycle and goes on in the next one.
        self._fill_walk: Optional[_TradeHistoryWalk] = None
        # The largest executed quantity the exchange has reported, by client order id. The answer that ends an order
        # need not repeat it.
        self._reported_executions: Dict[str, Decimal] = {}
        # The holds of the orders whose creation is not answered yet, by client order id. The exchange may not even have
        # the request.
        self._creations_in_progress: Dict[str, _CreationHold] = {}
        # The holds of the orders whose creation has ended without saying whether the exchange has them, by client order
        # id. Both kinds are taken off the balance answers, see _less_creation_holds.
        self._creation_holds: Dict[str, _CreationHold] = {}
        # What is missing of a balance that the holds have brought to zero, by asset, see _change_available_balance.
        self._missing_balances: Dict[str, Decimal] = {}
        # How many balance requests were sent. The number of a request says what its answer can know.
        self._balance_requests: int = 0
        self._balance_generations: Dict[str, float] = {}
        # The request whose answer has ended such a hold last. An earlier one that is answered after it is ignored.
        self._oldest_usable_balance_request: int = 0
        # By asset, the last balance request that was sent before the creation of an order was answered. Its answer may
        # have neither what the order holds nor what it has spent, whatever the stream brings in between.
        self._outdated_balance_requests: Dict[str, int] = {}
        # Orders that the exchange does not find, by client order id.
        self._misses: Dict[str, _Misses] = {}
        # The client order ids of the orders whose cancellation the exchange has accepted. It says nothing about their
        # end, see _place_cancel. It is remembered, because the answer to a second cancellation can be a refusal.
        self._accepted_cancellations: set = set()
        # Holds requests back while the exchange asks for a pause. It also refuses a creation that has waited for the rate
        # limit if new orders are not allowed any more by then.
        self._request_gate = web_utils.RequestGate(is_creation_stopped=lambda: self._balance_settling)
        self._status_turn: int = 0  # whose turn it is to be asked for while the API key is blocked
        # Trade rows that could not be read and were logged. The overlap reads them again, one line is enough.
        self._trade_rows_set_aside: set = set()
        self._bulk_fills_fetched_this_cycle: bool = False
        self._balance_ws_confirmed: bool = False
        self._balance_ws_subscription_time: Optional[float] = None
        BALANCE_WS_HEALTH_TIMEOUT = 60.0
        self._trading_fees: Dict[str, Decimal] = {}
        self._trading_fees_last_computed: float = 0.0
        self._trading_fees_ttl: float = 3600.0  # 1 hour cache TTL
        # Bulk /tickers snapshot cache (2026-07-13): hummingbot-api's ticker pool asks for
        # the last price of EVERY listed pair every 30s; served per-pair that was ~400
        # concurrent GET /ticker/{symbol} calls and an instant, total 429 storm. One
        # short-TTL snapshot serves any number of pairs; the lock makes it single-flight.
        self._tickers_snapshot_cache: Optional[Dict[str, float]] = None
        self._tickers_snapshot_ts: float = 0.0
        self._tickers_snapshot_lock: asyncio.Lock = asyncio.Lock()
        self._pre_adjusted_assets: Dict[str, float] = {}  # asset -> timestamp of last pre-adjust
        self._ws_reconnect_count: int = 0
        self._ws_reconnect_count_since_log: int = 0
        self._last_balance_health_log: float = 0.0
        self._api_latency_samples: Dict[str, list] = {}  # endpoint -> list of recent latencies (ms)
        self._api_latency_max_samples: int = 100
        self._error_counters: Dict[str, int] = {
            "order_reject_insufficient": 0,
            "order_reject_other": 0,
            "rest_5xx": 0,
            "rest_timeout": 0,
            "ws_reconnect": 0,
            "balance_poll_failure": 0,
        }
        self._error_counters_last_reset: float = time.time()
        self._balance_settling: bool = False
        self._balance_settle_start: float = 0.0
        # The number of the last reconnect. The balances and the orders are settled anew for each of them, and an answer
        # to a request from before it settles nothing, see _settle_after_reconnect.
        self._reconnect_number: int = 0
        self._balances_settled_after_reconnect: bool = True
        self._orders_reconciled_after_reconnect: bool = True
        # Not set from an interruption of the user stream until it is subscribed again. New orders wait for that too.
        self._stream_subscribed: asyncio.Event = asyncio.Event()
        self._stream_subscribed.set()
        self._last_subscription_error: float = 0.0  # when the log had the last error about a missing subscription
        self._balance_requests_before_reconnect: int = 0
        self._settling_task: Optional[asyncio.Task] = None
        self._settling_problems: Dict[str, str] = {}  # why the last attempt has failed, for the balances and the orders
        self._is_network_stopped: bool = False
        # NonKYC has returned successful but incomplete /balances snapshots in production
        # (for example, omitting a non-zero USDT row for one poll). Treating an omitted row as
        # zero can make shared-account controllers permanently write down their ledgers. Keep
        # an incomplete snapshot quarantined until REST explicitly reports every previously
        # non-zero omitted asset again. This condition must never fail open because of a timer.
        self._balance_snapshot_incomplete: bool = False
        self._missing_nonzero_balance_assets: set = set()
        self._last_incomplete_balance_warn: float = 0.0
        # Orphan exchange-order ids already warned about: a persistent orphan (e.g. an order
        # left by a previous session) otherwise re-warns at EVERY reconnect reconciliation.
        self._warned_orphan_ids: set = set()
        self._last_server_disconnect_time: float = 0.0
        self._SERVER_DISCONNECT_BACKOFF: float = 10.0
        self._balance_recheck_in_progress: bool = False
        # Persisted, bounded FIFO dedupe of already-processed exchange trade ids. /account/trades
        # returns the GLOBAL account trade list (the symbol filter is ignored), so the reconciliation
        # path can otherwise see and re-process the same trade many times across pairs and poll cycles.
        # Persisted via tracking_states so it survives restarts.
        self._processed_trade_ids: "OrderedDict[str, None]" = OrderedDict()
        # NKC-9: rate-limit state for unknown-order-status warnings, and per-order consecutive
        # unknown REST status counts (repeated unknowns trigger a reconciliation log).
        self._unknown_status_last_warn: Dict[str, float] = {}
        self._unknown_status_counts: Dict[str, int] = {}
        # NKC-2: rate-limit state for the catch-all WS error-frame warning.
        self._ws_error_frame_last_warn: float = 0.0
        # Read-only accounting of balance held by untracked ("orphan" = the operator's manual)
        # active exchange orders, per trading pair: {pair: {"quote": Decimal, "base": Decimal}}.
        # Refreshed by the post-reconnect reconciliation snapshot and by the subscribeReports
        # ack snapshot. Feeds the ladder understatement check (LOG-2'); never used to adopt,
        # track or cancel those orders.
        self._external_order_holds: Dict[str, Dict[str, Decimal]] = {}
        super().__init__(balance_asset_limit, rate_limits_share_pct)
        self.logger().info(
            "NonKYC connector supports LIMIT and MARKET order types. "
            "Post-only/maker-only (LIMIT_MAKER) orders are not supported by this exchange. "
            f"Market buys are {'allowed' if allow_market_buys else 'refused'}."
        )

    @property
    def balance_data_source(self) -> str:
        """Returns the current balance data source for operational visibility."""
        if not self.ENABLE_BALANCE_WS:
            return "rest_only"
        if self._balance_ws_confirmed:
            return "websocket_confirmed"
        if self._balance_ws_subscription_time is not None:
            return "websocket_pending"
        return "rest_fallback"

    def _reset_balance_ws_state(self):
        """
        Reset balance WebSocket confirmation state for a new session.
        Called on WS reconnect to ensure the watchdog can re-evaluate.
        """
        was_confirmed = self._balance_ws_confirmed
        self._balance_ws_confirmed = False
        self._balance_ws_subscription_time = time.time()
        if was_confirmed:
            self.logger().info(
                "Balance WS state reset for new session — awaiting re-confirmation"
            )

    def _settle_after_reconnect(self):
        """
        To be called when the user stream was interrupted. Messages can be missing from then on, so the balances and the
        orders are asked for. New orders stay blocked until both are settled and the stream is subscribed again, however
        long that takes. Cancelling is not blocked.

        Every interruption starts both parts over, because nobody knows what was missed since the one before. Without a
        connection the stream reports one every few seconds. The pause between failed attempts goes on growing then.
        process_subscription_snapshot starts them over too, if something has happened before the new subscription.
        """
        were_both_settled = self._are_balances_and_orders_settled
        self._reconnect_number += 1
        self._balance_requests_before_reconnect = self._balance_requests
        self._balances_settled_after_reconnect = False
        self._orders_reconciled_after_reconnect = False
        self._stream_subscribed.clear()
        self._enter_balance_settling()
        if were_both_settled or self._settling_task is None or self._settling_task.done():
            self._start_settling()

    @property
    def _are_balances_and_orders_settled(self) -> bool:
        return self._balances_settled_after_reconnect and self._orders_reconciled_after_reconnect

    @property
    def _is_settled_after_reconnect(self) -> bool:
        """Before the new subscription an order can end after it was asked for, and no message tells it. So the answers
        alone are not enough."""
        return self._are_balances_and_orders_settled and self._stream_subscribed.is_set()

    def _start_settling(self):
        self._stop_settling()
        if not self._is_network_stopped:  # otherwise the next start does it, see _note_network_start
            self._settling_task = safe_ensure_future(self._settle_until_all_is_known())

    def _stop_settling(self):
        if self._settling_task is not None:
            self._settling_task.cancel()
            self._settling_task = None

    async def _settle_until_all_is_known(self):
        """Asks for the balances and the orders until both are settled for the last reconnect. Only the part that is
        missing is asked for again. Then it waits for the new subscription of the stream and sends nothing: the data
        source of the stream connects again by itself."""
        pause = self._SETTLE_FIRST_PAUSE
        may_go_on_at_once = True
        while not self._is_settled_after_reconnect:
            if self._are_balances_and_orders_settled:
                await self._wait_for_the_subscription()
                continue
            reconnect = self._reconnect_number
            self._settling_problems = {}
            attempts = []
            if not self._balances_settled_after_reconnect:
                attempts.append(self._refresh_balances_after_reconnect())
            if not self._orders_reconciled_after_reconnect:
                attempts.append(self._reconcile_active_orders_after_reconnect())
            await safe_gather(*attempts)
            if self._are_balances_and_orders_settled:
                continue
            if may_go_on_at_once and not self._settling_problems and reconnect != self._reconnect_number:
                # Nothing has failed, but the stream was interrupted again meanwhile. Only the first time: a stream that
                # is interrupted during every attempt gets the pauses and the error below like any other failure.
                may_go_on_at_once = False
                continue
            if time.time() - self._balance_settle_start >= self._SETTLE_ERROR_AFTER:
                self._report_long_settling(f"The next attempt is in {pause:.0f} seconds.")
            await self._sleep(pause)
            pause = min(2 * pause, self._SETTLE_MAX_PAUSE)

    async def _wait_for_the_subscription(self):
        """Returns once the stream is subscribed, or once the log has the error that this takes long. Every failed
        connection starts this anew, so the time of the last error is kept outside."""
        next_error = max(self._balance_settle_start + self._SETTLE_ERROR_AFTER,
                         self._last_subscription_error + self._SETTLE_MAX_PAUSE)
        try:
            async with timeout(max(next_error - time.time(), 0)):
                await self._stream_subscribed.wait()
        except asyncio.TimeoutError:
            if not self._stream_subscribed.is_set():
                self._last_subscription_error = time.time()
                self._report_long_settling("The stream connects again by itself.")

    def _report_long_settling(self, what_is_next: str):
        no_answer = "there is no usable answer from after the last interruption"
        problems = [f"{part}: {self._settling_problems.get(part, no_answer)}" for part, is_settled in (
            ("balances", self._balances_settled_after_reconnect),
            ("orders", self._orders_reconciled_after_reconnect)) if not is_settled]
        if not self._stream_subscribed.is_set():
            problems.append("user stream: it is not subscribed again")
        self.logger().error(
            f"No new order has been allowed for {time.time() - self._balance_settle_start:.0f} seconds. The user stream "
            f"was interrupted, and it is still not known what was missed ({'; '.join(problems)}). {what_is_next}")

    async def _refresh_balances_after_reconnect(self):
        """One attempt to settle the balances. _update_balances says whether its answer can be used for that."""
        reconnect = self._reconnect_number
        problem = None
        try:
            async with timeout(self._SETTLE_ATTEMPT_TIMEOUT):
                await self._update_balances()
            if reconnect == self._reconnect_number:
                problem = (f"the answer is without {sorted(self._missing_nonzero_balance_assets)}"
                           if self._balance_snapshot_incomplete else
                           "the balances were asked for before the last order was confirmed")
        except Exception as error:
            # Not its repr. That of aiohttp can have the headers of the request, and with them the API key.
            problem = f"{type(error).__name__} {error}"
        if problem is not None and not self._balances_settled_after_reconnect:
            self._settling_problems["balances"] = problem
            self.logger().warning(f"Post-reconnect balance refresh failed: {problem}")

    async def start_network(self):
        await super().start_network()  # it stops the network first
        self._note_network_start()

    def _note_network_start(self):
        self._is_network_stopped = False
        if not self._is_settled_after_reconnect:
            self._start_settling()

    def _create_user_stream_tracker_task(self):
        return safe_ensure_future(self._run_user_stream())

    async def _run_user_stream(self):
        """The Hummingbot API calls stop_network and then starts the parts of the connector one by one, the user stream
        among them. It never calls start_network, so the start of the stream says that the network runs."""
        if self._is_network_stopped:  # not after start_network: that is through before this task has its first turn
            self._note_network_start()
        await self._user_stream_tracker.start()

    async def stop_network(self):
        # The end of the user stream counts as an interruption, but nothing is asked for while the network is stopped.
        self._is_network_stopped = True
        self._stop_settling()
        await super().stop_network()

    def _enter_balance_settling(self):
        if not self._balance_settling:
            self._balance_settling = True
            self._balance_settle_start = time.time()
        self.logger().info("Balance settling: ACTIVE — order creation paused until REST balance sync")
        self._emit_structured_event("balance_settling_entered", {
            "reason": "ws_reconnect",
        })

    def _exit_balance_settling(self):
        if self._balance_settling:
            if getattr(self, "_balance_snapshot_incomplete", False):
                self.logger().debug(
                    "Balance settling: REST snapshot is still incomplete; keeping order creation paused"
                )
                return
            # Wait for both balances AND active orders reconciliation, and for the new subscription
            if not self._is_settled_after_reconnect:
                self.logger().debug(
                    f"Balance settling: balances refreshed: {self._balances_settled_after_reconnect}, orders "
                    f"reconciled: {self._orders_reconciled_after_reconnect}, user stream subscribed: "
                    f"{self._stream_subscribed.is_set()}")
                return
            elapsed = time.time() - self._balance_settle_start
            self._balance_settling = False
            self.logger().info(f"Balance settling: RESOLVED after {elapsed:.1f}s — order creation resumed")
            self._emit_structured_event("balance_settling_exited", {
                "duration_s": round(elapsed, 1),
            })

    @property
    def is_balance_settling(self) -> bool:
        """True while a post-reconnect / post-fill REST balance sync is still in flight. Controllers
        should DEFER ledger/wallet over-claim reconciliation while this is True, since the cached
        wallet balance can be transiently stale-low and produce false over-claim positives."""
        return self._balance_settling

    # --- Persisted, bounded dedupe of processed exchange trade ids -------------------------------

    def _is_trade_processed(self, trade_id: str) -> bool:
        return str(trade_id) in self._processed_trade_ids

    def _mark_trade_processed(self, trade_id: str) -> None:
        tid = str(trade_id)
        if tid in self._processed_trade_ids:
            return
        self._processed_trade_ids[tid] = None
        while len(self._processed_trade_ids) > self._PROCESSED_TRADE_IDS_MAX:
            self._processed_trade_ids.popitem(last=False)  # FIFO: evict oldest

    @property
    def tracking_states(self) -> Dict[str, Any]:
        # Persist the dedupe set alongside the in-flight order states so it survives restarts.
        states = super().tracking_states
        processed = list(self._processed_trade_ids.keys())
        if self._last_trades_poll_nonkyc_timestamp > 0:
            processed.insert(0, f"{self._FILLS_WATERMARK_STATE_PREFIX}{self._last_trades_poll_nonkyc_timestamp}")
        for order_id, hold in self._all_creation_holds.items():
            if order_id in states:
                states[order_id][self._CREATION_HOLD_STATE_KEY] = [hold.asset, str(hold.amount)]
        states[self._PROCESSED_TRADE_IDS_STATE_KEY] = processed
        return states

    def restore_tracking_states(self, saved_states: Dict[str, Any]):
        processed = None
        if isinstance(saved_states, dict) and self._PROCESSED_TRADE_IDS_STATE_KEY in saved_states:
            # Copy + strip the reserved key so the order tracker only ever sees order states.
            saved_states = dict(saved_states)
            processed = saved_states.pop(self._PROCESSED_TRADE_IDS_STATE_KEY, None)
        super().restore_tracking_states(saved_states)
        self._creation_holds.update({
            order_id: self._restore_creation_hold(order, saved_states[order_id])
            for order_id, order in self._order_tracker.all_updatable_orders.items()
            if order_id in saved_states and order.exchange_order_id in self._NO_EXCHANGE_ORDER_ID})
        self._fill_recovery_pending = True
        self._fill_walk = None
        if processed:
            for tid in processed:
                if str(tid).startswith(self._FILLS_WATERMARK_STATE_PREFIX):
                    self._restore_fills_watermark(str(tid)[len(self._FILLS_WATERMARK_STATE_PREFIX):])
                else:
                    self._mark_trade_processed(str(tid))

    def _restore_creation_hold(self, order: InFlightOrder, saved_order: Dict[str, Any]) -> _CreationHold:
        """What the order held when it was sent. A state of a build that does not save it gives what is open of it."""
        saved_hold = saved_order.get(self._CREATION_HOLD_STATE_KEY)
        if saved_hold is not None:
            try:
                asset, amount = saved_hold
                hold = _CreationHold(asset, Decimal(amount))
                if asset in (order.base_asset, order.quote_asset) and hold.amount.is_finite() and hold.amount >= 0:
                    return hold
            except (ArithmeticError, TypeError, ValueError):
                pass
            self.logger().warning(
                f"What the order {order.client_order_id} holds cannot be read from the saved state ({saved_hold}). It is "
                f"calculated again.")
        return self._new_creation_hold(
            order.trading_pair, order.trade_type, order.amount - order.executed_amount_base, order.price)

    def _restore_fills_watermark(self, saved_watermark: str):
        try:
            watermark = float(saved_watermark)
        except ValueError:
            watermark = 0.0
        if math.isfinite(watermark) and watermark > 0:
            self._last_trades_poll_nonkyc_timestamp = watermark
        else:
            self.logger().warning(
                f"The saved time of the last fill poll cannot be read ({saved_watermark}). The first poll looks back "
                f"{CONSTANTS.ACCOUNT_TRADES_START_LOOKBACK / CONSTANTS.ONE_DAY:.0f} days, or to the oldest open order.")

    async def _safe_resolve_trading_pair(self, trade: Dict[str, Any]) -> Optional[str]:
        """Resolve a trade record's actual hb trading pair from its ``market.symbol`` (never from the
        loop/poll pair). Returns None if the symbol is missing or unknown to the symbol map."""
        symbol = None
        market = trade.get("market")
        if isinstance(market, dict):
            symbol = market.get("symbol")
        symbol = symbol or trade.get("symbol")
        if not symbol:
            return None
        try:
            return await self.trading_pair_associated_to_exchange_symbol(symbol=str(symbol))
        except Exception:
            return None

    async def _reconcile_active_orders_after_reconnect(self):
        """
        Fetch active orders from exchange after reconnect and reconcile with tracked orders. A tracked order that is not
        among them is asked for, and what the exchange says of it goes to the order tracker. That includes one that was
        sent and whose exchange id is not known yet.

        The orders count as reconciled only if the list was complete and readable and there is a usable answer about
        each of those orders, and once the tracker has processed it. Otherwise _settle_until_all_is_known tries again.
        """
        reconnect = self._reconnect_number
        problems = []
        try:
            async with timeout(self._SETTLE_ATTEMPT_TIMEOUT):
                exchange_orders, is_complete = await self._read_active_orders()
                if reconnect != self._reconnect_number:
                    return  # the stream was interrupted again since, so another list is asked for
                if not is_complete:
                    self.logger().warning(
                        f"Post-reconnect reconciliation: the exchange has listed {len(exchange_orders)} active orders, "
                        f"and there may be more. Orders that are not tracked locally, and what they hold, may be missing "
                        f"here.")
                    problems.append("the list of active orders may be incomplete")

                exchange_order_ids = set()
                for eo in exchange_orders:
                    try:
                        exchange_order_ids.add(self._read_id(eo, "id"))
                    except (KeyError, TypeError, ValueError):
                        pass  # _use_open_orders reports it

                tracked_exchange_ids = set()
                for o in self._order_tracker.active_orders.values():
                    if o.exchange_order_id:
                        tracked_exchange_ids.add(o.exchange_order_id)

                orphans = self._ids_of_others_among(exchange_orders)
                missing = self._sent_orders_not_among(exchange_orders)

                if missing:
                    missing_ids = {order.client_order_id: order.exchange_order_id for order in missing}
                    self.logger().warning(
                        f"Post-reconnect reconciliation: {len(missing)} tracked orders "
                        f"not found on exchange (may have filled/cancelled during disconnect): {missing_ids}"
                    )
                    for order in missing:
                        # An order can end while another one is asked for.
                        if order.client_order_id in self._order_tracker.active_orders:
                            problem = await self._reconcile_missing_order(order)
                            if problem is not None:
                                problems.append(problem)

                # Looked at again: an entry without a client order id can be an order of this bot, and only the answers
                # above tell its exchange id. An order can also have been confirmed or have ended meanwhile.
                orphans &= self._ids_of_others_among(exchange_orders)
                if orphans:
                    new_orphans = orphans - self._warned_orphan_ids
                    if new_orphans:
                        self.logger().warning(
                            f"Post-reconnect reconciliation: {len(orphans)} exchange orders "
                            f"not tracked locally (orphans): {orphans}. These hold balance on the "
                            "exchange; cancel manually if they are not intentional."
                        )
                    else:
                        self.logger().debug(
                            f"Post-reconnect reconciliation: {len(orphans)} known orphan(s) still "
                            f"active on exchange: {orphans}"
                        )
                # Replace (not update) so an orphan that resolves and later reappears warns again.
                self._warned_orphan_ids = set(orphans)
                if reconnect == self._reconnect_number:
                    # Refresh the read-only external-holds accounting from this reconciliation snapshot. After the
                    # questions about single orders: an entry without a client order id can be one of them, and only the
                    # answer tells its exchange id. It would count as an order of somebody else before.
                    problem = await self._use_open_orders(exchange_orders)
                    if problem is not None:
                        problems.append(problem)

                self._emit_structured_event("post_reconnect_order_reconciliation", {
                    "exchange_active": len(exchange_order_ids),
                    "tracked_active": len(tracked_exchange_ids),
                    "orphans": len(orphans),
                    "missing_from_exchange": len(missing),
                })
        except Exception as e:
            problems.append(f"{type(e).__name__} {e}")  # not its repr, see _refresh_balances_after_reconnect
        if problems:
            self._settling_problems["orders"] = "; ".join(problems)
            self.logger().warning(f"Post-reconnect order reconciliation failed: {self._settling_problems['orders']}")
        elif reconnect == self._reconnect_number:
            self._orders_reconciled_after_reconnect = True
            # Now try to exit balance settling (balances may already be refreshed)
            self._exit_balance_settling()

    async def _reconcile_missing_order(self, order: InFlightOrder) -> Optional[str]:
        """
        Asks for an order that is not among the active ones, records its trades, and passes its state on. When this
        returns, the tracker has processed the state and everybody has heard of an end.

        :return: what is still not known about it, None if the answer was usable or the order has ended meanwhile. "Order
            not found" is not usable: it says neither what became of the order nor what it has filled. It ends no order
            either. The status poll is asked for, because only that counts such answers, see _end_of_missing_order.
        """
        try:
            order_update = await self._request_order_status(order)
        except Exception as error:
            if order.client_order_id not in self._order_tracker.active_orders:
                return None
            if self._is_order_not_found_during_status_update_error(status_update_exception=error):
                self._ask_for_active_order_soon(order.client_order_id)
            return f"the status of order {order.client_order_id} cannot be read ({type(error).__name__} {error})"
        # Shielded, because an attempt that runs out of time must not stop the tracker between the end of an order and
        # its event.
        await asyncio.shield(self._order_tracker.process_order_update(order_update))
        if self._are_fills_missing(order, OrderState.FAILED, {}):
            return (f"the exchange has reported an executed quantity of "
                    f"{self._reported_executions.get(order.client_order_id)} for order {order.client_order_id}, but its "
                    f"recorded fills add up to {order.executed_amount_base}")
        return None

    def _sent_orders_not_among(self, open_orders: List[Any]) -> List[InFlightOrder]:
        """The active orders of this bot that a list of open orders shows neither by the exchange id nor by the client
        order id. An order without an exchange id counts only if it was sent, which its hold says. The two kinds of ids
        are kept apart: the client order id of somebody else on the account can be any text, also the exchange id of an
        order of this bot."""
        listed_ids, listed_client_ids = set(), set()
        for entry in open_orders:
            for field, ids in (("id", listed_ids), ("userProvidedId", listed_client_ids)):
                try:
                    ids.add(self._read_id(entry, field))
                except (KeyError, TypeError, ValueError):
                    pass
        listed_ids.difference_update(self._NO_EXCHANGE_ORDER_ID)
        return [order for client_id, order in self._order_tracker.active_orders.items()
                if client_id not in listed_client_ids and order.exchange_order_id not in listed_ids
                and (order.exchange_order_id is not None or client_id in self._all_creation_holds)]

    def _ids_of_others_among(self, open_orders: List[Any]) -> set:
        """The exchange ids of the entries of a list of open orders that are not orders of this bot. An order whose
        creation is not answered yet has only its client order id here. One that has ended a moment ago is an order of
        this bot, too: the list can be older than its end."""
        orders = self._order_tracker.all_fillable_orders
        own_ids = {order.exchange_order_id for order in orders.values()}.difference(self._NO_EXCHANGE_ORDER_ID)
        ids_of_others = set()
        for entry in open_orders:
            try:
                exchange_order_id = self._read_id(entry, "id")
            except (KeyError, TypeError, ValueError):
                continue  # _use_open_orders reports it
            try:
                is_own = self._read_id(entry, "userProvidedId") in orders
            except (KeyError, TypeError, ValueError):
                is_own = False  # somebody who places an order by hand need not give it one
            if not is_own and exchange_order_id not in own_ids:
                ids_of_others.add(exchange_order_id)
        return ids_of_others

    async def process_subscription_snapshot(self, open_orders: Any):
        """
        To be called with the list of open orders that comes with every subscription of the user stream. From here on
        the stream tells what happens, so new orders are allowed again if everything else is settled.

        After an interruption the balances and the orders are asked for before the stream is subscribed again. What
        happens between those answers and the subscription is in neither of them, and no message tells it. But an order
        that has ended by then is not in this list. So if one of this bot is missing, both parts are settled once more,
        now with the stream running. If none is, this sends nothing. An answer that is no list shows none of them.
        """
        is_list = isinstance(open_orders, list)
        missing = self._sent_orders_not_among(open_orders if is_list else [])
        if self._reconnect_number > 0:  # the first subscription after the start follows no interruption
            if missing:
                missing_ids = [order.client_order_id for order in missing]
                self.logger().warning(
                    f"The new subscription of the user stream does not list {missing_ids}. The balances and the orders "
                    f"are asked for again.")
                self._settle_after_reconnect()
            elif self._balance_snapshot_incomplete:
                # The last balance answer is later than the one that has settled the balances. They are asked for again.
                self._balances_settled_after_reconnect = False
        self._stream_subscribed.set()
        problem = (await self._use_open_orders(open_orders) if is_list
                   else f"the answer is not a list but {type(open_orders).__name__}")
        if problem is not None:
            self.logger().warning(f"The open orders that came with the subscription: {problem}")
        self._exit_balance_settling()

    async def _use_open_orders(self, open_orders: List[Any]) -> Optional[str]:
        """
        Takes from a list of open orders what was executed of the orders of this bot, and what the others hold.

        :return: None, or why the list is not used for the holds. The last ones stay then: with an entry that cannot be
            read they would be too small.
        """
        reasons = []
        for entry in open_orders:
            try:
                self._check_open_order_fields(entry)
            except (ArithmeticError, KeyError, TypeError, ValueError) as reason:
                reasons.append(repr(reason))
        if not reasons:
            await self._update_external_holds_from_order_snapshot(open_orders)
            return None
        await self._note_reported_executions(open_orders)
        return f"{len(reasons)} of {len(open_orders)} entries of the list of open orders cannot be read ({reasons[0]})"

    @classmethod
    def _check_open_order_fields(cls, entry: Dict[str, Any]):
        """Raises if an entry of a list of open orders does not say which order it is and what that holds. A market that
        the connector does not know is no error: an order in it holds nothing that a pair of this bot needs."""
        cls._read_id(entry, "id")
        if entry["userProvidedId"] not in (None, ""):  # an order that somebody has placed by hand need not have one
            cls._read_id(entry, "userProvidedId")
        market = entry.get("market")
        cls._read_text(market if not entry.get("symbol") and isinstance(market, dict) else entry, "symbol")
        side = cls._read_text(entry, "side").lower()
        if side not in ("buy", "sell"):
            raise ValueError(f"its side is {side!r}")
        for field in ("quantity", "executedQuantity") + (("price",) if side == "buy" else ()):
            cls._read_finite_number(entry, field)

    def external_order_holds(self, trading_pair: str) -> Dict[str, Decimal]:
        """Balance held by untracked (manual/external) active exchange orders for the pair.
        Returns {"quote": Decimal, "base": Decimal}; zeros when no snapshot has run or no
        external orders exist. Read-only accounting — feeds the ladder understatement check."""
        holds = self._external_order_holds.get(trading_pair)
        if holds is None:
            return {"quote": Decimal("0"), "base": Decimal("0")}
        return dict(holds)

    async def _update_external_holds_from_order_snapshot(self, orders: List[Dict[str, Any]]):
        """Recompute `_external_order_holds` from a full open-orders snapshot (the REST
        post-reconnect reconciliation response, or the subscribeReports ack `result`).

        For each ACTIVE order not tracked locally (matched by neither exchange id nor
        client/userProvidedId — the latter covers UNKNOWN-sentinel orders). One of this bot that has
        ended since the list was made is none of them either:
          BUY:  quote hold = price × (quantity − executedQuantity)
          SELL: base hold  = remaining quantity
        The dict is REPLACED wholesale so holds of orders that resolved since the last
        snapshot are cleared. NO cancellation, NO tracking-adoption."""
        if not isinstance(orders, list):
            return
        await self._note_reported_executions(orders)
        tracked = self._order_tracker.all_orders
        tracked_exchange_ids = {o.exchange_order_id for o in tracked.values() if o.exchange_order_id}
        tracked_client_ids = set(tracked.keys())
        holds: Dict[str, Dict[str, Decimal]] = {}
        for eo in orders:
            if not isinstance(eo, dict):
                continue
            try:
                if eo.get("isActive") is False:
                    continue
                eo_id = str(eo.get("id") or "")
                client_id = str(eo.get("userProvidedId") or "")
                if (eo_id and eo_id in tracked_exchange_ids) or (client_id and client_id in tracked_client_ids):
                    continue
                symbol = eo.get("symbol")
                if not symbol and isinstance(eo.get("market"), dict):
                    symbol = eo["market"].get("symbol")
                if not symbol:
                    continue
                trading_pair = await self.trading_pair_associated_to_exchange_symbol(symbol=str(symbol))
                quantity = Decimal(str(eo.get("quantity", "0")))
                executed = Decimal(str(eo.get("executedQuantity") or "0"))
                remaining = quantity - executed
                if remaining <= 0:
                    continue
                pair_holds = holds.setdefault(
                    trading_pair, {"quote": Decimal("0"), "base": Decimal("0")})
                side = str(eo.get("side", "")).lower()
                if side == "buy":
                    price = Decimal(str(eo.get("price", "0")))
                    pair_holds["quote"] += price * remaining
                elif side == "sell":
                    pair_holds["base"] += remaining
            except (KeyError, InvalidOperation, TypeError, ValueError):
                self.logger().debug(
                    f"Skipping malformed order in external-holds snapshot: {eo}", exc_info=True)
                continue
        self._external_order_holds = holds

    def _emit_structured_event(self, event_type: str, payload: dict):
        """Emit a structured JSON event to the forensic log and JSONL ledger."""
        try:
            from hummingbot.logger.structured_event_logger import get_structured_logger
            get_structured_logger().emit(event_type, connector="nonkyc", **payload)
        except Exception:
            pass
        try:
            import json
            import logging as _logging
            event = {
                "event_type": event_type,
                "connector": "nonkyc",
                "timestamp_ms": int(time.time() * 1e3),
                **payload
            }
            json_str = json.dumps(event)
            self.logger().info(f"[STRUCTURED_EVENT] {json_str}")
            _logging.getLogger("hummingbot.structured_events").info(json_str)
        except Exception:
            pass

    def _record_api_latency(self, endpoint: str, latency_ms: float):
        if endpoint not in self._api_latency_samples:
            self._api_latency_samples[endpoint] = []
        samples = self._api_latency_samples[endpoint]
        samples.append(latency_ms)
        if len(samples) > self._api_latency_max_samples:
            samples.pop(0)

    def _increment_error(self, category: str):
        if category in self._error_counters:
            self._error_counters[category] += 1

    def _get_and_reset_error_summary(self) -> str:
        elapsed = time.time() - self._error_counters_last_reset
        non_zero = {k: v for k, v in self._error_counters.items() if v > 0}
        summary = f"Errors ({elapsed:.0f}s window): "
        if non_zero:
            summary += ", ".join(f"{k}={v}" for k, v in non_zero.items())
        else:
            summary += "none"
        for k in self._error_counters:
            self._error_counters[k] = 0
        self._error_counters_last_reset = time.time()
        return summary

    def _log_order_lifecycle(self, order_id: str, stage: str, details: str = ""):
        """Structured order lifecycle log for easy tracing."""
        self.logger().info(f"[ORDER {order_id}] {stage}{' — ' + details if details else ''}")

    @staticmethod
    def nonkyc_order_type(order_type: OrderType) -> str:
        """
        Map Hummingbot OrderType to NonKYC API type string.

        NonKYC does not support a native post-only/maker-only order type.
        LIMIT_MAKER is rejected with ValueError since it would silently
        convert to a regular limit order that can cross the spread.
        """
        if order_type == OrderType.LIMIT_MAKER:
            raise ValueError(
                "NonKYC does not support LIMIT_MAKER (post-only) orders. "
                "Use OrderType.LIMIT instead. Note: limit orders on NonKYC may take liquidity."
            )
        return order_type.name.lower()

    @staticmethod
    def to_hb_order_type(nonkyc_type: str) -> OrderType:
        """Convert NonKYC order type to Hummingbot OrderType. Defaults to LIMIT for unknown types."""
        try:
            return OrderType[nonkyc_type.upper()]
        except KeyError:
            logging.getLogger(__name__).warning(
                f"Unknown NonKYC order type '{nonkyc_type}', defaulting to LIMIT"
            )
            return OrderType.LIMIT

    @property
    def authenticator(self):
        return NonkycAuth(
            api_key=self.api_key,
            secret_key=self.secret_key,
            time_provider=self._time_synchronizer)

    @property
    def name(self) -> str:
        return "nonkyc"

    @property
    def rate_limits_rules(self):
        return CONSTANTS.RATE_LIMITS

    @property
    def domain(self):
        return self._domain

    @property
    def client_order_id_max_length(self):
        return CONSTANTS.MAX_ORDER_ID_LEN

    @property
    def client_order_id_prefix(self):
        return CONSTANTS.HBOT_ORDER_ID_PREFIX

    @property
    def trading_rules_request_path(self):
        return CONSTANTS.MARKETS_INFO_PATH_URL

    @property
    def trading_pairs_request_path(self):
        return CONSTANTS.MARKETS_INFO_PATH_URL

    @property
    def check_network_request_path(self):
        return CONSTANTS.PING_PATH_URL

    @property
    def trading_pairs(self):
        return self._trading_pairs

    @property
    def real_time_balance_update(self) -> bool:
        return True

    @property
    def is_cancel_request_in_exchange_synchronous(self) -> bool:
        return True

    @property
    def is_trading_required(self) -> bool:
        return self._trading_required

    def supported_order_types(self):
        return [OrderType.LIMIT, OrderType.MARKET]

    async def get_all_pairs_prices(self) -> List[Dict[str, str]]:
        pairs_prices = await self._api_get(path_url=CONSTANTS.TICKER_BOOK_PATH_URL)
        return pairs_prices

    def _is_request_exception_related_to_time_synchronizer(self, request_exception: Exception):
        # True would send the request a second time. No error does so: a creation is sent only once, the count of the
        # misses would not see the answer that comes before the second one, and what the exchange writes about the clock
        # is a text, which is not read. The clock is measured before every polling cycle, so a wrong one does not last.
        return False

    def _is_order_not_found_during_status_update_error(self, status_update_exception: Exception) -> bool:
        return web_utils.read_error_code(status_update_exception) == str(CONSTANTS.ORDER_NOT_EXIST_ERROR_CODE)

    def _is_order_not_found_during_cancelation_error(self, cancelation_exception: Exception) -> bool:
        return web_utils.read_error_code(cancelation_exception) == str(CONSTANTS.UNKNOWN_ORDER_ERROR_CODE)

    def _create_web_assistants_factory(self) -> WebAssistantsFactory:
        return web_utils.build_api_factory(
            throttler=self._throttler,
            time_synchronizer=self._time_synchronizer,
            domain=self._domain,
            auth=self._auth,
            request_gate=self._request_gate)

    def _create_order_tracker(self) -> ClientOrderTracker:
        return _NonkycOrderTracker(connector=self)

    def _create_order_book_data_source(self) -> OrderBookTrackerDataSource:
        return NonkycAPIOrderBookDataSource(
            trading_pairs=self._trading_pairs,
            connector=self,
            domain=self.domain,
            api_factory=self._web_assistants_factory)

    def _create_user_stream_data_source(self) -> UserStreamTrackerDataSource:
        return NonkycAPIUserStreamDataSource(
            auth=self._auth,
            trading_pairs=self._trading_pairs,
            connector=self,
            api_factory=self._web_assistants_factory,
            domain=self.domain,
        )

    def buy_reserve_rate(self, trading_pair: str) -> Optional[Decimal]:
        """Taker rate of _new_creation_hold, including the estimate until the account has supplied a rate."""
        try:
            base, quote = split_hb_trading_pair(trading_pair)
            rate = self.get_fee(base, quote, OrderType.LIMIT, TradeType.BUY, Decimal(1), Decimal(1), is_maker=False).percent
            rate = Decimal(str(rate))
            return rate if rate.is_finite() else None
        except Exception:
            return None

    def _get_fee(self,
                 base_currency: str,
                 quote_currency: str,
                 order_type: OrderType,
                 order_side: TradeType,
                 amount: Decimal,
                 price: Decimal = s_decimal_NaN,
                 is_maker: Optional[bool] = None) -> TradeFeeBase:
        is_maker = is_maker or False
        fee_pct = None
        if self._trading_fees:
            fee_key = "maker_fee" if is_maker else "taker_fee"
            fee_pct = self._trading_fees.get(fee_key)
        if fee_pct is None:
            fee_pct = self.estimate_fee_pct(is_maker)
        # BUY fees are charged in quote (added to cost); SELL fees are deducted from returns
        if order_side == TradeType.BUY:
            return AddedToCostTradeFee(percent=fee_pct)
        return DeductedFromReturnsTradeFee(percent=fee_pct)

    @classmethod
    def _extract_fee_token_and_amount(cls, trade_data: Dict[str, Any], quote_asset: str) -> Tuple[str, Decimal]:
        """Extract fee token and amount, respecting alternateFeeAsset if present. Raises if the fee is missing or is
        not a number: neither means a fee of zero."""
        alt_asset = trade_data.get("alternateFeeAsset")
        if alt_asset not in (None, ""):
            if not isinstance(alt_asset, str) or not alt_asset.strip():
                raise ValueError(f"its alternateFeeAsset is {alt_asset!r}")
            return alt_asset, cls._read_number(trade_data, "alternateFee")
        # WS reports use 'tradeFee', REST uses 'fee'
        has_only_trade_fee = "tradeFee" in trade_data and trade_data.get("fee") in (None, "", 0)
        return quote_asset, cls._read_number(trade_data, "tradeFee" if has_only_trade_fee else "fee")

    def _check_market_buy(self, order_type: OrderType, trade_type: TradeType):
        """Raises if this is a market buy and they are not allowed."""
        if order_type is OrderType.MARKET and trade_type is TradeType.BUY and not self._allow_market_buys:
            # The words of the base class for an order type that is not supported. The position executor does not try
            # again then.
            raise ValueError(
                f"A purchase with {order_type} is not in the list of supported order types: nobody has verified whether "
                f"NonKYC takes its quantity in the base or in the quote asset. It was not sent, see allow_market_buys.")

    async def _create_order(self,
                            trade_type: TradeType,
                            order_id: str,
                            trading_pair: str,
                            amount: Decimal,
                            order_type: OrderType,
                            price: Optional[Decimal] = None,
                            **kwargs):
        """Refuses a market buy before the base class asks for a price, which it compares with the minimum value of an
        order. If the order book is empty or missing that raises, and the order would stay open without having been
        sent."""
        try:
            self._check_market_buy(order_type, trade_type)
        except ValueError as refusal:
            self.start_tracking_order(
                order_id=order_id, exchange_order_id=None, trading_pair=trading_pair, trade_type=trade_type,
                price=price, amount=amount, order_type=order_type, **kwargs)
            self._on_order_failure(
                order_id=order_id, trading_pair=trading_pair, amount=amount, trade_type=trade_type,
                order_type=order_type, price=price, exception=refusal, **kwargs)
            return
        await super()._create_order(
            trade_type=trade_type, order_id=order_id, trading_pair=trading_pair, amount=amount, order_type=order_type,
            price=price, **kwargs)

    # NOTE: The connector reports accurate available/held balances. However, position
    # executors that create exit orders (take-profit/stop-loss) must size them from
    # connector-reported *spendable free* balance, not the nominal filled quantity.
    # See RCA report 2026-03-26 Issue 5 for details.
    async def _place_order(self,
                           order_id: str,
                           trading_pair: str,
                           amount: Decimal,
                           trade_type: TradeType,
                           order_type: OrderType,
                           price: Decimal,
                           **kwargs) -> Tuple[str, float]:
        """
        Creates the order. Raises if it was not sent or if the exchange has rejected it. If nobody can say whether the
        exchange has it, the order is kept with the exchange id "UNKNOWN" and looked up by its client order id.
        """
        self._check_market_buy(order_type, trade_type)  # here too, because this is the only place that sends an order
        amount_str = f"{amount:f}"
        type_str = NonkycExchange.nonkyc_order_type(order_type)
        side_str = CONSTANTS.SIDE_BUY if trade_type is TradeType.BUY else CONSTANTS.SIDE_SELL
        symbol = await self.exchange_symbol_associated_to_pair(trading_pair=trading_pair)

        api_params = {"symbol": symbol,
                      "side": side_str,
                      "quantity": amount_str,
                      "type": type_str,
                      "userProvidedId": order_id}
        if order_type is OrderType.LIMIT:
            price_str = f"{price:f}"
            api_params["price"] = price_str

        hold = (self._creations_in_progress.get(order_id)
                or self._new_creation_hold(trading_pair, trade_type, amount, price))
        # A restart before the creation is answered must find the order. What ends it saves the state again.
        self._save_tracking_states(
            f"Order {order_id} could not be saved before it is sent. A restart before its creation is answered would "
            f"forget it")
        t_start = time.monotonic()
        try:
            order_result = await self._api_post(
                path_url=CONSTANTS.CREATE_ORDER_PATH_URL,
                data=api_params,
                is_auth_required=True)
        except Exception as e:
            self._record_api_latency("createorder", (time.monotonic() - t_start) * 1000)
            if not self._is_creation_outcome_unknown(e):
                raise
            return self._keep_order_of_unknown_outcome(order_id, hold, e)
        t_elapsed = (time.monotonic() - t_start) * 1000
        self._record_api_latency("createorder", t_elapsed)
        if self._is_rejection(order_result):
            raise IOError(f"The exchange has rejected the order: {order_result}")

        try:
            transact_time = order_result["createdAt"] * 1e-3
        except (KeyError, TypeError):
            transact_time = self._time_synchronizer.time()
        tracked_order = self._order_tracker.fetch_tracked_order(order_id)
        if tracked_order is not None:
            o_id = await self._exchange_order_id_after_creation(tracked_order, order_result)
        else:
            # An empty id must not become the id of the order: no message and no trade would match it.
            o_id = str((order_result.get("id") if isinstance(order_result, dict) else None)
                       or self.UNKNOWN_EXCHANGE_ORDER_ID)
        if o_id == self.UNKNOWN_EXCHANGE_ORDER_ID and tracked_order is not None:
            self._look_for_created_order(order_id, hold)
        self.logger().debug(
            f"REST latency: createorder {trading_pair} {trade_type.name} -> "
            f"{t_elapsed:.0f}ms (id={o_id})"
        )
        # 2500ms: NonKYC createorder averages 771-1329ms with normal peaks to ~2549ms;
        # the previous 2000ms threshold flagged routine traffic.
        if t_elapsed > 2500:
            self.logger().warning(
                f"REST SLOW: createorder {trading_pair} took {t_elapsed:.0f}ms "
                f"(threshold: 2500ms)"
            )
        self._log_order_lifecycle(order_id, "PLACED",
            f"{trade_type.name} {amount} {trading_pair} @ {price} -> exch_id={o_id}")
        try:
            from hummingbot.logger.structured_event_logger import get_structured_logger
            get_structured_logger().emit("order_submit_requested",
                connector="nonkyc",
                client_order_id=order_id,
                trading_pair=trading_pair,
                trade_type=trade_type.name,
                order_type=order_type.name,
                price=str(price),
                amount=str(amount),
                exchange_order_id=None if o_id == self.UNKNOWN_EXCHANGE_ORDER_ID else o_id,
            )
        except Exception:
            pass
        return o_id, transact_time

    def _save_tracking_states(self, consequence_of_failure: str):
        """Has the recorder save the state of the connector now. By itself it does so only when an order was created, and
        when one that was created has filled or ends."""
        from hummingbot.connector.markets_recorder import MarketsRecorder

        recorder = MarketsRecorder._shared_instance
        if recorder is None or self not in recorder._markets:
            return
        try:
            with recorder.sql_manager.get_new_session() as session:
                with session.begin():
                    recorder.save_market_states(recorder.config_file_path, self, session=session)
        except Exception as error:
            self.logger().warning(f"{consequence_of_failure}: {error!r}")

    @staticmethod
    def _is_creation_outcome_unknown(error: Exception) -> bool:
        """
        True if the exchange may have the order although the request that creates it has ended with this error. It does
        not have it if the request was not sent, or if the answer is a refusal: HTTP 401, or any other 4xx with one of
        the published codes. An answer with HTTP 5xx is none, it has placed orders all the same.
        """
        if isinstance(error, _NOT_SENT_ERRORS):
            return False
        http_status = re.search(r"HTTP status is (\d+)", str(error))
        if http_status is None or not http_status[1].startswith("4"):
            return True
        return (http_status[1] != "401"
                and web_utils.read_error_code(error) not in CONSTANTS.CREATION_REFUSAL_ERROR_CODES)

    @staticmethod
    def _is_rejection(answer: Any) -> bool:
        """
        True if the answer to a creation (HTTP 200) names no order but one of the published codes for a refusal. Nobody
        knows what any other answer without an order id means for the order, so its outcome is unknown then.
        """
        return (isinstance(answer, dict) and not answer.get("id")
                and web_utils.read_error_code(answer) in CONSTANTS.CREATION_REFUSAL_ERROR_CODES)

    def _look_for_created_order(self, order_id: str, hold: _CreationHold):
        """Nobody can say whether the exchange has the order. Its funds stay reserved, and the status poll asks for it by
        its client order id. The time in which the exchange has to show it begins now."""
        self._creation_holds[order_id] = hold
        self._misses[order_id] = _Misses(
            not_before=self._time_synchronizer.time() + CONSTANTS.ORDER_NOT_FOUND_MIN_SECONDS)
        self._poll_notifier.set()

    def _keep_order_of_unknown_outcome(
            self, order_id: str, hold: _CreationHold, error: Exception) -> Tuple[str, float]:
        """The exchange id and the time of an order that may be live although its creation has ended with an error."""
        category, classification = self._classify_order_error(error)
        if category != "order_reject_other":
            self._increment_error(category)
        # Not repr(error): that of an aiohttp error can have the headers of the request, and with them the API key.
        reason = f"{classification}: {type(error).__name__} {str(error)[:150]}"
        # While the answer was awaited, a message of the stream or a status poll can have found the order, and it can
        # have been cancelled by its client order id or have filled.
        order = self._order_tracker.fetch_order(order_id)
        if order is not None and order.current_state in self._FINAL_ORDER_STATES:
            self._log_order_lifecycle(
                order_id, "CREATION NOT ANSWERED",
                f"{reason}. The order has ended as {order.current_state.name} before.")
        else:
            self._log_order_lifecycle(order_id, "OUTCOME UNKNOWN", reason)
            self.logger().warning(
                f"Nobody can say whether the exchange has placed order {order_id} ({reason}). The order is kept, and "
                f"looked up by its client order id.")
            if order is None or order.exchange_order_id in self._NO_EXCHANGE_ORDER_ID:
                self._look_for_created_order(order_id, hold)
        exchange_order_id = order.exchange_order_id if order is not None else None
        return exchange_order_id or self.UNKNOWN_EXCHANGE_ORDER_ID, self._time_synchronizer.time()

    async def _place_order_and_process_update(self, order: InFlightOrder, **kwargs) -> str:
        """
        Takes what the order holds off the available balance from the moment it is sent, so that all controllers see it
        at once. If the exchange refuses the order, or if it was not sent, the funds are given back. An order that has
        ended before its creation is answered gives back only what it has not spent. Otherwise the next balance of the
        exchange replaces the value. If nobody can say whether the exchange has the order, its hold stays until that is
        known, see _less_creation_holds.
        """
        # Server disconnect backoff
        server_disconnect_age = time.time() - self._last_server_disconnect_time
        if server_disconnect_age < self._SERVER_DISCONNECT_BACKOFF:
            remaining = self._SERVER_DISCONNECT_BACKOFF - server_disconnect_age
            self.logger().info(
                f"Order creation deferred: server disconnect {server_disconnect_age:.1f}s ago, "
                f"backing off for {remaining:.1f}s more"
            )
            raise Exception(
                f"Order creation backed off: ServerDisconnectedError {server_disconnect_age:.1f}s ago"
            )
        if self._balance_settling:
            elapsed = time.time() - self._balance_settle_start
            if getattr(self, "_balance_snapshot_incomplete", False):
                missing_assets = sorted(getattr(self, "_missing_nonzero_balance_assets", set()))
                raise Exception(
                    f"Order creation blocked: incomplete REST balance snapshot omitted previously "
                    f"non-zero asset(s) {missing_assets}. Waiting for a complete REST balance sync."
                )
            # No timer ends this. Only the answers of the exchange do, see _settle_after_reconnect.
            raise Exception(
                f"Order creation blocked: balance settling in progress (elapsed={elapsed:.1f}s, balances "
                f"settled: {self._balances_settled_after_reconnect}, orders settled: "
                f"{self._orders_reconciled_after_reconnect}, user stream subscribed: "
                f"{self._stream_subscribed.is_set()}). Waiting for REST balance sync after reconnect.")
        # Taken off the balance before the order is sent, and not only once it is answered: another order would count on
        # the same funds meanwhile. Calculated once, because the rates of the account can change until the answer comes.
        order_id = order.client_order_id
        hold = self._new_creation_hold(order.trading_pair, order.trade_type, order.amount, order.price)
        self._creations_in_progress[order_id] = hold
        previous = self._account_available_balances.get(hold.asset, Decimal("0"))
        self._change_available_balance(hold.asset, -hold.amount)
        adjusted = self._account_available_balances.get(hold.asset, Decimal("0"))
        if adjusted != previous:
            self.logger().debug(
                f"Local balance pre-adjust: {order.trade_type.name} {order_id} holds {hold.amount} {hold.asset}, "
                f"available {previous} -> {adjusted}")
            self._emit_structured_event("local_balance_pre_adjust_applied", {
                "side": order.trade_type.name,
                "asset": hold.asset,
                "previous": str(previous),
                "adjusted": str(adjusted),
                "order_id": order_id,
            })
        is_held = False
        try:
            exchange_order_id = await super()._place_order_and_process_update(order, **kwargs)
            # The exchange holds the funds now, or may be doing so. An order that has ended before its creation was
            # answered holds nothing any more.
            is_held = order.current_state not in self._FINAL_ORDER_STATES
            return exchange_order_id
        except asyncio.CancelledError:
            # The order can have been sent, so nobody can say whether the exchange has it.
            is_held = order.current_state not in self._FINAL_ORDER_STATES
            if is_held and order.exchange_order_id in self._NO_EXCHANGE_ORDER_ID:
                self._look_for_created_order(order_id, hold)
            raise
        finally:
            self._creations_in_progress.pop(order_id, None)
            given_back = Decimal("0") if is_held else max(Decimal("0"), hold.amount - hold.spent(order))
            self._change_available_balance(hold.asset, given_back)
            if given_back < hold.amount:
                # A balance that was asked for before may have neither the hold nor what has filled.
                self._pre_adjusted_assets[hold.asset] = time.time()
                self._outdated_balance_requests[hold.asset] = self._balance_requests
                if not is_held:
                    self._poll_notifier.set()  # only a new balance says what the fills have cost

    def _new_creation_hold(
            self, trading_pair: str, trade_type: TradeType, amount: Decimal, price: Optional[Decimal]) -> _CreationHold:
        """What the exchange reserves for an order: for a purchase with the taker fee, which covers both maker and taker
        fills. A market buy has no price and gets no hold (NKC-6): nobody has verified whether its amount is in the base
        or in the quote asset, so there is nothing sound to hold until the exchange reports it."""
        base_asset, quote_asset = split_hb_trading_pair(trading_pair)
        if trade_type is TradeType.SELL:
            return _CreationHold(base_asset, amount)
        if price is None or price.is_nan():
            return _CreationHold(quote_asset, Decimal("0"))
        fee_pct = self._trading_fees.get("taker_fee")
        if fee_pct is None:  # a rate of zero is a rate, too
            fee_pct = Decimal(str(self.estimate_fee_pct(is_maker=False)))
        return _CreationHold(quote_asset, amount * price * (1 + fee_pct))

    def _extend_creation_hold(self, order: InFlightOrder):
        """The fills of an order can cost more than it holds: its fee rate was only the default, or it is a market buy,
        which holds nothing. The difference is taken off the balance once the fill is recorded."""
        hold = self._all_creation_holds.get(order.client_order_id)
        if hold is None or hold.has_ended:
            return
        excess = hold.spent(order) - hold.amount
        if excess > 0:
            hold.amount += excess
            self._change_available_balance(hold.asset, -excess)

    def _change_available_balance(self, asset: str, change: Decimal):
        """Takes what an order holds off the available balance, or gives it back. The balance is never shown below zero.
        What is missing then is remembered, so that no more is given back than was taken."""
        available = self._account_available_balances.get(asset, Decimal("0"))
        exact = change + (available if available > 0 else -self._missing_balances.get(asset, Decimal("0")))
        self._missing_balances[asset] = max(Decimal("0"), -exact)
        if max(Decimal("0"), exact) != available:
            self._account_available_balances[asset] = max(Decimal("0"), exact)

    @property
    def _all_creation_holds(self) -> Dict[str, _CreationHold]:
        """The holds of the orders whose creation is not answered yet, or has an unknown outcome, by client order id."""
        return {**self._creations_in_progress, **self._creation_holds}

    def _less_creation_holds(self, asset: str, available: Decimal, request: Optional[int] = None) -> Decimal:
        """
        What a balance answer calls available, less the holds of the orders whose creation is not answered yet or has an
        unknown outcome. The exchange can still be working on such an order, and its answer does not have the hold then.

        :param request: the number of the balance request that is answered, None for a message of the stream. Nobody can
            say from when the balance in a message is.
        """
        self._settle_creation_holds()
        # If the outcome was known when this balance was asked for, it has what the exchange holds.
        held = sum((hold.amount for hold in self._all_creation_holds.values() if hold.asset == asset
                    and (request is None or hold.settled_at is None or request <= hold.settled_at)), Decimal("0"))
        self._missing_balances[asset] = max(Decimal("0"), held - available)
        return max(Decimal("0"), available - held) if held > 0 else available

    def _settle_creation_holds(self, ended_order_id: Optional[str] = None):
        """Notes for which of these holds the outcome is known now: the exchange has named the order, so its own balance
        has the hold, or the order has ended. A balance answer that is still on its way can be from before that. So the
        hold stays until a balance request is answered that was sent later. Such a request is made at once, unless the
        creation is not answered yet: its answer is the normal end of the hold."""
        orders = self._order_tracker.all_updatable_orders
        for order_id, hold in self._all_creation_holds.items():
            order = orders.get(order_id)
            if hold.settled_at is None and (
                    order is None or order_id == ended_order_id
                    or order.exchange_order_id not in self._NO_EXCHANGE_ORDER_ID):
                hold.settled_at = self._balance_requests
                if order_id in self._creation_holds:
                    self._poll_notifier.set()

    def _end_creation_holds(self, request: int):
        """Ends the settled holds once the answer to a later balance request has been used."""
        for order_id, hold in self._all_creation_holds.items():
            if hold.settled_at is not None and request > hold.settled_at:
                self._creation_holds.pop(order_id, None)
                # Nothing is left to give back when the creation is answered later.
                hold.amount, hold.has_ended = Decimal("0"), True
                self._oldest_usable_balance_request = request

    def _classify_order_error(self, exception: Exception) -> Tuple[str, str]:
        """The error counter and the name for an error of a creation, for the log. A lost connection also starts the
        pause that _place_order_and_process_update makes before the next order. The text of an answer never does."""
        error_str = str(exception).lower()
        if isinstance(exception, aiohttp.ServerDisconnectedError):
            self._last_server_disconnect_time = time.time()
            return "rest_5xx", "Server disconnected"
        if "insufficient" in error_str or "20001" in str(exception):
            return "order_reject_insufficient", "Insufficient funds"
        if any(t in error_str for t in ("500", "502", "503", "504", "server error")):
            return "rest_5xx", "Exchange server error"
        if isinstance(exception, asyncio.TimeoutError) or any(t in error_str for t in ("timeout", "timed out")):
            return "rest_timeout", "Timeout"
        return "order_reject_other", "Other"

    def _on_order_failure(
        self,
        order_id: str,
        trading_pair: str,
        amount: Decimal,
        trade_type: TradeType,
        order_type: OrderType,
        price: Optional[Decimal],
        exception: Exception,
        **kwargs,
    ):
        # Classify and count for error summary
        error_str = str(exception).lower()
        category, classification = self._classify_order_error(exception)
        self._increment_error(category)

        self._log_order_lifecycle(order_id, "REJECTED", f"{classification}: {str(exception)[:150]}")
        try:
            from hummingbot.logger.structured_event_logger import get_structured_logger
            get_structured_logger().emit("order_submit_rejected",
                connector="nonkyc",
                client_order_id=order_id,
                trading_pair=trading_pair,
                trade_type=trade_type.name,
                order_type=order_type.name,
                price=str(price) if price else None,
                amount=str(amount),
                error_classification=classification,
                error_message=str(exception)[:200],
            )
        except Exception:
            pass

        super()._on_order_failure(
            order_id=order_id, trading_pair=trading_pair, amount=amount,
            trade_type=trade_type, order_type=order_type, price=price,
            exception=exception, **kwargs,
        )
        # Emit detailed balance context for insufficient-funds failures
        if "insufficient" in error_str or "20001" in str(exception):
            try:
                base_asset, quote_asset = trading_pair.split("-")
                avail_base = self._account_available_balances.get(base_asset, Decimal("0"))
                total_base = self._account_balances.get(base_asset, Decimal("0"))
                held_base = total_base - avail_base
                avail_quote = self._account_available_balances.get(quote_asset, Decimal("0"))
                total_quote = self._account_balances.get(quote_asset, Decimal("0"))

                active_sell_count = 0
                active_buy_count = 0
                total_sell_held = Decimal("0")
                total_buy_held = Decimal("0")
                for oid, tracked in self._order_tracker.active_orders.items():
                    if tracked.trading_pair == trading_pair:
                        if tracked.trade_type == TradeType.SELL:
                            active_sell_count += 1
                            total_sell_held += tracked.amount - tracked.executed_amount_base
                        elif tracked.trade_type == TradeType.BUY:
                            active_buy_count += 1
                            total_buy_held += (tracked.amount - tracked.executed_amount_base) * tracked.price

                self.logger().warning(
                    f"INSUFFICIENT FUNDS CONTEXT: {trading_pair} {trade_type.name} "
                    f"attempted={amount} price={price} | "
                    f"{base_asset}: avail={avail_base:.8f} held={held_base:.8f} total={total_base:.8f} | "
                    f"{quote_asset}: avail={avail_quote:.8f} total={total_quote:.8f} | "
                    f"Active orders on pair: {active_sell_count} sells (holding ~{total_sell_held:.8f} {base_asset}), "
                    f"{active_buy_count} buys (holding ~{total_buy_held:.8f} {quote_asset})"
                )
            except Exception as ctx_err:
                self.logger().debug(f"Failed to log insufficient funds context: {repr(ctx_err)}")

    async def _place_cancel(self, order_id: str, tracked_order: InFlightOrder):
        """
        Sends the cancellation of one order. No answer to it says what the order has filled, so none of them is a
        success by itself: it returns True, which finishes the order as cancelled, only if the order itself says so when
        it is asked for afterwards, see _is_cancelled_on_exchange. Until then the order stays open.
        """
        cancel_id = tracked_order.exchange_order_id
        if cancel_id in self._NO_EXCHANGE_ORDER_ID:
            # Fallback: NonKYC API accepts cancel by userProvidedId
            cancel_id = tracked_order.client_order_id
            self.logger().info(
                f"cancel: exchange_order_id unavailable for {order_id}, "
                f"falling back to client_order_id: {cancel_id}"
            )
        api_params = {
            "id": cancel_id,
        }
        self._log_order_lifecycle(order_id, "CANCEL_SENT", f"exch_id={cancel_id}")
        try:
            from hummingbot.logger.structured_event_logger import get_structured_logger
            get_structured_logger().emit("order_cancel_requested",
                connector="nonkyc",
                client_order_id=order_id,
                trading_pair=tracked_order.trading_pair,
                exchange_order_id=str(cancel_id),
            )
        except Exception:
            pass
        t_start = time.monotonic()
        try:
            # async_timeout (not asyncio.timeout): asyncio.timeout needs Python >= 3.11 while
            # the env pin allows resolving lower; async_timeout raises asyncio.TimeoutError so
            # the except clause below is unchanged. Keeps parity with cancel_all.
            async with timeout(self._CANCEL_REQUEST_TIMEOUT):
                cancel_result = await self._api_post(
                    path_url=CONSTANTS.CANCEL_ORDER_PATH_URL,
                    data=api_params,
                    is_auth_required=True)
        except asyncio.TimeoutError:
            t_elapsed = (time.monotonic() - t_start) * 1000
            self._record_api_latency("cancelorder", t_elapsed)
            self.logger().warning(
                f"Cancel request timed out after {self._CANCEL_REQUEST_TIMEOUT}s for {order_id}. "
                f"Will retry on next cycle."
            )
            self._emit_structured_event("cancel_request_timeout", {
                "order_id": order_id,
                "timeout_s": self._CANCEL_REQUEST_TIMEOUT,
            })
            self._ask_for_active_order_soon(order_id)  # the exchange can have cancelled it all the same
            return False
        except Exception as cancel_error:
            if not self._is_order_not_found_during_cancelation_error(cancel_error):
                self._ask_for_active_order_soon(order_id)  # here too
                raise
            # The order has filled, was cancelled before, cannot be cancelled yet, or cannot be found. Only a status
            # answer says which of them, so this one does not count as a sign that the order is gone.
            self.logger().warning(f"Failed to cancel order {order_id} (order not found). Its status is asked for.")
            return await self._is_cancelled_on_exchange(tracked_order)
        t_elapsed = (time.monotonic() - t_start) * 1000
        self._record_api_latency("cancelorder", t_elapsed)
        self.logger().debug(
            f"REST latency: cancelorder {tracked_order.trading_pair} -> {t_elapsed:.0f}ms"
        )
        if t_elapsed > 2000:
            self.logger().warning(
                f"REST SLOW: cancelorder {tracked_order.trading_pair} took {t_elapsed:.0f}ms"
            )
        if self._names_cancelled_order(cancel_result, tracked_order):
            self._misses.pop(order_id, None)  # the exchange has the order
            self._accepted_cancellations.add(order_id)
        else:
            self.logger().warning(
                f"The answer to the cancellation of order {order_id} refuses it or does not name it: "
                f"{str(cancel_result)[:200]}. Its status is asked for.")
        is_cancelled = await self._is_cancelled_on_exchange(tracked_order)
        if self._names_cancelled_order(cancel_result, tracked_order):
            # The answer to a cancellation by the client order id can name an exchange id that is known only now.
            self._accepted_cancellations.add(order_id)
        return is_cancelled

    @classmethod
    def _names_cancelled_order(cls, answer: Any, order: InFlightOrder) -> bool:
        """True if the answer to a cancellation names this order, by its exchange id or its client order id. A refusal
        does not count: an id in it can be just the one that was sent, also if the exchange does not know the order."""
        try:
            is_named = cls._read_id(answer, "id") in (order.exchange_order_id, order.client_order_id)
        except (KeyError, TypeError, ValueError):
            return False
        return is_named and not cls._is_refusal(answer)

    @staticmethod
    def _is_refusal(answer: Any) -> bool:
        """True if the answer to a cancellation, of one order or of a whole market, says that it was not accepted."""
        return isinstance(answer, dict) and (
            answer.get("success", True) is not True or bool(answer.get("error"))
            or web_utils.read_error_code(answer) is not None)

    @property
    def accepted_cancellations(self) -> frozenset:
        """The client order ids of the orders whose cancellation the exchange has accepted by now. TradingCore reads it
        while a stop waits for their end, because an answer can still come after cancel_all has returned."""
        return frozenset(self._accepted_cancellations)

    async def _is_cancelled_on_exchange(self, order: InFlightOrder) -> bool:
        """
        Asks for an order after its cancellation, records its trades, and passes its state on. True only if the exchange
        calls it cancelled and its recorded fills are complete. Otherwise the order stays as the exchange describes it,
        or as it was if there is no usable answer, and the next status poll asks again.
        """
        try:
            async with timeout(self._CANCEL_REQUEST_TIMEOUT):
                order_update = await self._request_order_status(order)
        except Exception as status_error:
            self.logger().warning(
                f"Nobody can say yet whether order {order.client_order_id} is cancelled, because its status and its "
                f"trades cannot be read: {type(status_error).__name__} {status_error}")
            self._ask_for_active_order_soon(order.client_order_id)
            return False
        # The base class reports the end once more after _place_cancel. The tracker takes only the first one.
        self._order_tracker.process_order_update(order_update)
        if order_update.new_state == OrderState.CANCELED:
            return True
        self._ask_for_active_order_soon(order.client_order_id)
        return False

    def _ask_for_active_order_soon(self, order_id: str):
        if order_id in self._order_tracker.active_orders:  # the loop of the lost orders asks for those by itself
            self._poll_notifier.set()

    async def cancel_all(self, timeout_seconds: float) -> List[CancellationResult]:
        """
        Cancel open orders, with two modes controlled by ``_cancel_exchange_orphans``.

        **Default mode** (``_cancel_exchange_orphans=False``):
            Only cancels orders tracked by this bot instance, individually via
            ``_cancel_all_fallback()``.  Does NOT query ``/account/orders`` or call
            ``/cancelallorders``.  Safe for shared API keys where multiple bots or
            manual trades coexist on the same account.

        **Orphan-recovery mode** (``_cancel_exchange_orphans=True``):
            Queries the exchange for ALL active orders, detects orphans (orders
            present on the exchange but not tracked locally), and batch-cancels per
            symbol via ``/cancelallorders``.  Only enable this with a dedicated API
            key that is not shared with other sessions.  Its answer confirms no single
            order, so each tracked order is asked for afterwards.

        :param timeout_seconds: maximum time to wait for cancel operations
        :return: list of CancellationResult for each tracked order. It is a success only if the exchange calls the order
            cancelled and its fills are recorded. Until then ``accepted`` says whether the exchange has accepted a
            cancellation of it.
        """
        # Collect locally tracked incomplete orders for result reporting. Their state decides and not is_done: that is true
        # as soon as less than a billionth is left, which of a large order can be a quantity that still trades.
        tracked_orders = {o.client_order_id: o for o in self.in_flight_orders.values() if o.is_open}

        # Default safe mode: only cancel orders this bot instance is tracking
        if not self._cancel_exchange_orphans:
            return await self._cancel_all_fallback(timeout_seconds, tracked_orders)

        confirmed_ids = set()  # kept outside, so that what is confirmed counts also if the time runs out for the others
        try:
            async with timeout(timeout_seconds):
                # Step 1: Query ALL active orders from the exchange
                try:
                    exchange_orders, is_complete = await self._read_active_orders()
                except Exception as e:
                    self.logger().warning(
                        f"Failed to query active orders from exchange: {type(e).__name__} {e}. "
                        f"Falling back to individual cancel."
                    )
                    # Fall back to base class behavior (cancel tracked orders individually)
                    return await self._cancel_all_fallback(timeout_seconds, tracked_orders)
                if not is_complete:
                    self.logger().warning(
                        f"cancel_all: the exchange has listed {len(exchange_orders)} active orders, and there may be "
                        f"more. Orphaned orders in markets that are not listed stay open.")
                await self._note_reported_executions(exchange_orders)

                # Step 2: Detect orphans — orders on exchange but not in local tracker — and the symbols with orders
                symbols_with_orders = set()
                listed_order_ids = set()  # the client order ids of the tracked ones among them
                for ex_order in exchange_orders:
                    if not isinstance(ex_order, dict):
                        self.logger().warning(f"An entry of the active orders cannot be read: {ex_order!r}")
                        continue
                    # Defensive symbol extraction (top-level or nested under market)
                    market = ex_order.get("market")
                    symbol = ex_order.get("symbol") or (market.get("symbol") if isinstance(market, dict) else None)
                    has_symbol = isinstance(symbol, str) and symbol != ""
                    if has_symbol:
                        symbols_with_orders.add(symbol)
                    listed_order = self._order_shown_by(ex_order)
                    if listed_order is not None:
                        listed_order_ids.add(listed_order.client_order_id)
                    else:
                        self.logger().warning(
                            f"Orphaned order detected on exchange: id={ex_order.get('id')}, "
                            f"symbol={symbol}, side={ex_order.get('side', '?')}, "
                            f"price={ex_order.get('price', '?')}, "
                            f"qty={ex_order.get('quantity', '?')}. "
                            f"{'Will be cancelled.' if has_symbol else 'Its symbol cannot be read, so it stays open.'}"
                        )

                if not symbols_with_orders and not tracked_orders:
                    self.logger().info("cancel_all: No active orders on exchange and no tracked orders.")
                    return []

                # Step 3: Also include symbols from tracked orders that might not be on exchange yet
                symbol_by_order_id = {}
                for client_oid, order in tracked_orders.items():
                    try:
                        symbol_by_order_id[client_oid] = await self.exchange_symbol_associated_to_pair(
                            trading_pair=order.trading_pair
                        )
                    except Exception:
                        pass  # Symbol mapping not available, the order is cancelled individually
                symbols_with_orders.update(symbol_by_order_id.values())

                # Convert to stable list for deterministic zip alignment
                symbols_list = sorted(symbols_with_orders)

                # Step 4: Batch cancel per symbol
                async def cancel_symbol(symbol: str) -> dict:
                    # Only those that the exchange certainly had before. Another one can arrive after the cancellation.
                    covered_ids = [
                        order_id for order_id, order_symbol in symbol_by_order_id.items() if order_symbol == symbol
                        and (order_id in listed_order_ids
                             or tracked_orders[order_id].exchange_order_id not in self._NO_EXCHANGE_ORDER_ID)]
                    answer = await self._cancel_all_for_symbol(symbol)
                    # Noted at once: the time can run out while another symbol is not answered yet.
                    if not self._is_refusal(answer):
                        self._accepted_cancellations.update(covered_ids)
                    return answer

                cancel_results = await safe_gather(
                    *(cancel_symbol(symbol) for symbol in symbols_list), return_exceptions=True)

                # Log results per symbol
                for symbol, cr in zip(symbols_list, cancel_results):
                    if isinstance(cr, Exception):
                        self.logger().warning(f"Failed to cancel orders for {symbol}: {cr}")
                    else:
                        self.logger().info(f"cancel_all for {symbol}: {cr}")

                # Step 5: The answer for a symbol confirms no single order, so each tracked one is asked for. One whose
                # symbol was not cancelled gets a cancellation of its own.
                cancelled_symbols = {
                    symbol for symbol, cr in zip(symbols_list, cancel_results) if not isinstance(cr, Exception)}

                async def confirm(order: InFlightOrder):
                    order_id = order.client_order_id
                    if symbol_by_order_id.get(order_id) in cancelled_symbols:
                        is_cancelled = order.is_cancelled or await self._is_cancelled_on_exchange(order)
                    else:
                        is_cancelled = await self._execute_cancel(order.trading_pair, order_id) is not None
                    if is_cancelled:
                        confirmed_ids.add(order_id)

                await safe_gather(*(confirm(order) for order in tracked_orders.values()), return_exceptions=True)

        except asyncio.TimeoutError:
            self._note_cancel_all_timeout(timeout_seconds)
        except Exception:
            self.logger().network(
                "Unexpected error cancelling orders.",
                exc_info=True,
                app_warning_msg="Failed to cancel orders. Check API key and network connection."
            )
        return self._cancellation_results(tracked_orders, confirmed_ids)

    def _note_cancel_all_timeout(self, timeout_seconds: float):
        self.logger().warning(f"cancel_all timed out after {timeout_seconds}s")
        self._poll_notifier.set()  # the exchange can have cancelled orders whose requests were given up

    def _cancellation_results(
            self, tracked_orders: Dict[str, InFlightOrder], confirmed_ids: set) -> List[CancellationResult]:
        """One result for each order. The stream or a status poll can have confirmed a cancellation meanwhile, too."""
        cancelled_ids = {order_id for order_id, order in tracked_orders.items()
                         if order_id in confirmed_ids or order.is_cancelled}
        unconfirmed_ids = self._accepted_cancellations - cancelled_ids
        return [CancellationResult(order_id, order_id in cancelled_ids, accepted=order_id in unconfirmed_ids)
                for order_id in tracked_orders]

    async def _post_cancel_for_whole_symbol(self, symbol: str) -> Any:
        """
        The only place that sends POST /cancelallorders. It cancels the orders of everybody who uses the account in this
        market, so outside the orphan mode it is refused, and nothing is sent.
        """
        self._check_orphan_mode()
        return await self._api_post(
            path_url=CONSTANTS.CANCEL_ALL_ORDERS_PATH_URL,
            data={"symbol": symbol},
            is_auth_required=True,
            limit_id=CONSTANTS.CANCEL_ALL_ORDERS_PATH_URL,
        )

    def _check_orphan_mode(self):
        if not self._cancel_exchange_orphans:
            raise PermissionError(
                "Cancelling all orders of a market is refused: it would cancel orders of others on this account too. "
                "Only the orphan mode allows it, see cancel_exchange_orphans.")

    async def _cancel_all_for_symbol(self, symbol: str) -> dict:
        """
        Call POST /cancelallorders for a single symbol. Only in the orphan mode.

        :param symbol: Exchange symbol in slash format (e.g., "BTC/USDT")
        :return: API response dict
        :raises: Exception on API error
        """
        response = await self._post_cancel_for_whole_symbol(symbol)
        # The endpoint returns HTTP 200 even for errors — check response body
        if isinstance(response, dict) and "error" in response:
            error_msg = response["error"].get("description", response["error"].get("message", "Unknown"))
            raise IOError(f"cancelallorders failed for {symbol}: {error_msg}")
        return response

    async def _cancel_all_fallback(
        self,
        timeout_seconds: float,
        tracked_orders: dict,
    ) -> List[CancellationResult]:
        """
        Cancel tracked orders individually, and no others. This is what cancel_all does unless
        the orphan mode is on, and also in that mode when the /account/orders query fails.
        """
        confirmed_ids = set()

        async def cancel(order: InFlightOrder):
            if await self._execute_cancel(order.trading_pair, order.client_order_id) is not None:
                confirmed_ids.add(order.client_order_id)

        try:
            async with timeout(timeout_seconds):
                await safe_gather(*(cancel(order) for order in tracked_orders.values()), return_exceptions=True)
        except asyncio.TimeoutError:
            self._note_cancel_all_timeout(timeout_seconds)
        except Exception:
            self.logger().network("Unexpected error in cancel fallback.", exc_info=True)
        return self._cancellation_results(tracked_orders, confirmed_ids)

    async def cancel_all_orders_on_exchange(self, trading_pair: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        Cancels all open orders on the exchange, optionally filtered by trading pair.
        NonKYC's /cancelallorders endpoint requires a symbol parameter, so when
        trading_pair is None, we fan out across all pairs with tracked orders.
        It also cancels the orders of others on the account, so it is refused with a
        PermissionError unless the orphan mode is on.

        :param trading_pair: if provided (Hummingbot format, e.g. 'BTC-USDT'),
                             only cancel orders for this pair. If None, cancel all active pairs.
        :return: list of cancelled order data dicts from the exchange
        """
        self._check_orphan_mode()
        results = []

        if trading_pair is not None:
            result = await self._cancel_all_for_pair(trading_pair)
            results.extend(result)
        else:
            # Fan out across all pairs with active orders
            active_pairs = set()
            for order in self._order_tracker.active_orders.values():
                active_pairs.add(order.trading_pair)

            for pair in active_pairs:
                try:
                    result = await self._cancel_all_for_pair(pair)
                    results.extend(result)
                except Exception as e:
                    self.logger().warning(f"Failed to cancel all orders for {pair}: {e}")

        return results

    async def _cancel_all_for_pair(self, trading_pair: str) -> List[Dict[str, Any]]:
        """Cancel all orders for a specific trading pair."""
        symbol = await self.exchange_symbol_associated_to_pair(trading_pair=trading_pair)
        result = await self._post_cancel_for_whole_symbol(symbol)

        # Check for error responses (NonKYC can return errors inside HTTP 200)
        if isinstance(result, dict) and "error" in result:
            raise IOError(f"Cancel all orders failed for {trading_pair}: {result['error']}")

        return result if isinstance(result, list) else [result] if isinstance(result, dict) else []

    async def _format_trading_rules(self, exchange_info_dict: Dict[str, Any]) -> List[TradingRule]:
        trading_pair_rules = exchange_info_dict
        retval = []
        for rule in filter(nonkyc_utils.is_market_active, trading_pair_rules):
            try:
                try:
                    trading_pair = await self.trading_pair_associated_to_exchange_symbol(symbol=rule.get("symbol"))
                except KeyError:
                    # Not in the symbol map (e.g. filtered out or a race with a fresh listing) —
                    # nothing to parse; skip quietly instead of dumping the full rule at ERROR.
                    self.logger().debug(
                        f"Skipping trading rule for unmapped symbol {rule.get('symbol')}.")
                    continue
                price_decimals = Decimal(rule.get("priceDecimals"))
                quantity_decimals = Decimal(rule.get("quantityDecimals"))

                min_price_increment = Decimal(10) ** (-int(price_decimals))
                min_base_amount_increment = Decimal(10) ** (-int(quantity_decimals))

                retval.append(
                    TradingRule(
                        trading_pair,
                        min_order_size=Decimal(str(rule.get("minimumQuantity", min_base_amount_increment))),
                        max_order_size=Decimal(str(rule.get("maximumQuantity"))) if rule.get("maximumQuantity") else Decimal("Inf"),
                        min_price_increment=min_price_increment,
                        min_base_amount_increment=min_base_amount_increment,
                        min_notional_size=Decimal(str(rule.get("minQuote", 0))) if rule.get("isMinQuoteActive") else Decimal("0"),
                        supports_market_orders=bool(rule.get("allowMarketOrders", True)),
                    ))

            except Exception as e:
                self.logger().exception(f"Error parsing the trading pair rule {rule}. Skipping.")
        return retval

    async def _update_trading_rules(self):
        exchange_info = await self._make_trading_rules_request()
        # Refresh the symbol map BEFORE formatting rules: a pair listed since the last poll is
        # absent from the old map, and formatting against the old map raised a noisy KeyError
        # (e.g. a new listing appearing mid-session) while delaying its rules by one full cycle.
        self._initialize_trading_pair_symbols_from_exchange_info(exchange_info=exchange_info)
        trading_rules_list = await self._format_trading_rules(exchange_info)
        # Detect trading rule changes before overwriting (LOG 14)
        for new_rule in trading_rules_list:
            pair = new_rule.trading_pair
            old_rule = self._trading_rules.get(pair)
            if old_rule is not None:
                changes = []
                if old_rule.min_order_size != new_rule.min_order_size:
                    changes.append(f"min_order_size: {old_rule.min_order_size} -> {new_rule.min_order_size}")
                if old_rule.min_price_increment != new_rule.min_price_increment:
                    changes.append(f"tick_size: {old_rule.min_price_increment} -> {new_rule.min_price_increment}")
                if old_rule.min_base_amount_increment != new_rule.min_base_amount_increment:
                    changes.append(f"qty_step: {old_rule.min_base_amount_increment} -> {new_rule.min_base_amount_increment}")
                if old_rule.min_notional_size != new_rule.min_notional_size:
                    changes.append(f"min_notional: {old_rule.min_notional_size} -> {new_rule.min_notional_size}")
                if changes:
                    self.logger().warning(
                        f"TRADING RULES CHANGED for {pair}: {', '.join(changes)}"
                    )
        self._trading_rules.clear()
        for trading_rule in trading_rules_list:
            self._trading_rules[trading_rule.trading_pair] = trading_rule

    def _get_poll_interval(self, timestamp: float) -> float:
        # A live user stream makes the polls rare. The minute of the one status request while the API key is blocked
        # would then end just after such a poll, and the request would wait for the next one.
        return self.SHORT_POLL_INTERVAL if self._request_gate.is_key_blocked else super()._get_poll_interval(timestamp)

    async def _update_time_synchronizer(self, pass_on_non_cancelled_error: bool = False):
        if self._request_gate.is_closed:
            return  # the last known offset stays
        # A request that fails raises nothing here: the synchronizer logs the error and keeps the last known offset.
        await self._time_synchronizer.update_server_time_offset_with_time_provider(
            time_provider=web_utils.get_current_server_time(
                throttler=self._throttler, domain=self.domain, request_gate=self._request_gate))

    async def _make_network_check_request(self):
        try:
            await super()._make_network_check_request()
        except Exception:
            # An exchange that asks for a pause has just answered. The connector would be stopped otherwise, and with it
            # the status requests and the user stream.
            if not self._request_gate.is_closed:
                raise

    async def _status_polling_loop_fetch_updates(self):
        if self._request_gate.is_key_blocked:
            await self._update_orders()  # nothing else is sent then
            return
        # NKC-7: try/finally — an exception mid-cycle previously left the flag stuck True,
        # permanently disabling per-order fill recovery in _all_trade_updates_for_order.
        try:
            # Only a bulk poll that read everything replaces the per-order requests of this cycle.
            self._bulk_fills_fetched_this_cycle = bool(await self._update_order_fills_from_trades())
            await super()._status_polling_loop_fetch_updates()
            self._settle_creation_holds()
            if any(hold.settled_at == self._balance_requests for hold in self._creation_holds.values()):
                # The balances and the orders are asked for at the same time, so the balance can be from before.
                await self._update_all_balances()
        finally:
            self._bulk_fills_fetched_this_cycle = False

    async def _update_trading_fees(self):
        """
        Reads the maker and the taker rate of the account, which the exchange gives in percent. They are asked for once
        in _trading_fees_ttl seconds at most. If that fails, the last known rates stay, or the defaults if there are none.
        """
        now = self._time_synchronizer.time()
        if (self._trading_fees
                and (now - self._trading_fees_last_computed) < self._trading_fees_ttl):
            return

        try:
            answer = await self._api_get(path_url=CONSTANTS.TRADING_FEES_PATH_URL, is_auth_required=True)
            rates = {"maker_fee": self._read_number(answer, "makerFee") / 100,
                     "taker_fee": self._read_number(answer, "takerFee") / 100}
            if not all(0 <= rate < 1 for rate in rates.values()):
                raise ValueError(f"the rates are {answer}")
            self._trading_fees = rates
            self._trading_fees_last_computed = now
            self.logger().info(
                f"Trading fees of the account: maker={rates['maker_fee']:.6f}, taker={rates['taker_fee']:.6f}")
        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger().network(
                "Error reading the trading fees of the account.",
                exc_info=True,
                app_warning_msg=f"Could not read the trading fees of {self.name}. The last known rates stay, or the "
                                f"defaults if there are none yet.")

    async def _user_stream_event_listener(self):
        """
        This functions runs in background continuously processing the events received from the exchange by the user
        stream data source. It keeps reading events from the queue until the task is interrupted.
        The events received are balance updates, order updates and trade events.
        """
        # Start balance WS health timer
        if self._balance_ws_subscription_time is None:
            self._balance_ws_subscription_time = time.time()
        async for event_message in self._iter_user_event_queue():
            event_type = None
            try:
                # Balance WS health check — warn if subscription sent but no events received
                if (self._balance_ws_subscription_time is not None
                        and not self._balance_ws_confirmed
                        and time.time() - self._balance_ws_subscription_time > 60.0):
                    self.logger().warning(
                        "NonKYC private balance WebSocket: NO CONFIRMATION received within 60s. "
                        "Auto-disabling the balance WS for this session. "
                        "REST polling will handle balance updates."
                    )
                    self.ENABLE_BALANCE_WS = False  # Prevent re-subscription on WS reconnect
                    self._balance_ws_subscription_time = None  # Don't warn again

                event_type = event_message.get("method")

                # Handle subscription responses (have "id" but no "method")
                # subscribeBalances returns balance data in "result" field directly
                if event_type is None and "result" in event_message:
                    result = event_message["result"]
                    # Check if this looks like a balance array
                    if (isinstance(result, list) and result
                            and isinstance(result[0], dict)
                            and "ticker" in result[0]
                            and "available" in result[0]):
                        if not self._balance_ws_confirmed:
                            self.logger().info(
                                "NonKYC private balance WebSocket: CONFIRMED "
                                "(received balance data in subscribeBalances response)"
                            )
                            self._balance_ws_confirmed = True
                        for balance_entry in result:
                            asset_name = balance_entry["ticker"]
                            free_balance = self._less_creation_holds(asset_name, Decimal(balance_entry["available"]))
                            total_balance = Decimal(balance_entry["available"]) + Decimal(balance_entry["held"])
                            self._account_available_balances[asset_name] = free_balance
                            self._account_balances[asset_name] = total_balance
                            self._balance_generations.pop(asset_name, None)
                        self.logger().debug(
                            f"Processed {len(result)} assets from subscribeBalances response"
                        )
                    continue  # Don't fall through to method-based handlers

                if event_type == "report":
                    message_params = event_message.get('params', {})
                    self._order_shown_by(message_params)  # also if the report cannot be used for anything else
                    reportType = message_params.get('reportType')
                    client_order_id = message_params.get("userProvidedId")
                    named_order = self._order_tracker.all_fillable_orders.get(client_order_id)
                    if named_order is not None and not await self._is_message_about(named_order, message_params):
                        continue

                    if reportType == "trade":
                        tracked_order = self._order_tracker.all_fillable_orders.get(client_order_id)
                        trade_update = None
                        if tracked_order is not None:
                            # NKC-1(b): a WS report carries the real exchange id — repair the
                            # "UNKNOWN" placement sentinel so REST polling/cancel can use it.
                            self._repair_unknown_exchange_order_id(tracked_order, message_params.get("id"))
                            trade_update = self._trade_update_from_report(message_params, tracked_order)
                        else:
                            symbol = message_params.get('symbol', '')
                            parts = symbol.split('/') if symbol else []
                            if len(parts) < 2:
                                self.logger().warning(
                                    f"Could not parse quote asset from symbol '{symbol}' in trade report. Skipping.")
                                continue
                        if trade_update is not None:
                            self._order_tracker.process_trade_update(trade_update)
                            # The fill poll after a restart reads days of trades. It must know this one, also when
                            # the order is no longer tracked then.
                            self._mark_trade_processed(trade_update.trade_id)
                            # Tag fill source for provenance tracking
                            tracked_order.fill_sources[str(message_params["tradeId"])] = "ws"
                            try:
                                from hummingbot.logger.structured_event_logger import get_structured_logger
                                _sel = get_structured_logger()
                                _best_bid = _best_ask = None
                                _ob = self.get_order_book(tracked_order.trading_pair)
                                if _ob:
                                    _best_bid = float(_ob.get_price(False)) if _ob.get_price(False) else None
                                    _best_ask = float(_ob.get_price(True)) if _ob.get_price(True) else None
                                _sel.emit("connector_fill_received",
                                    connector="nonkyc", source="ws",
                                    order_id=client_order_id,
                                    trade_id=str(message_params["tradeId"]),
                                    trading_pair=tracked_order.trading_pair,
                                    side=tracked_order.trade_type.name,
                                    fill_price=str(message_params["tradePrice"]),
                                    fill_amount=str(message_params["tradeQuantity"]),
                                    exchange_timestamp_ms=message_params["updatedAt"],
                                    is_taker=trade_update.is_taker,
                                    best_bid=_best_bid, best_ask=_best_ask,
                                    balance_settling=self._balance_settling)
                            except Exception:
                                pass
                            self._log_order_lifecycle(client_order_id, "FILL",
                                f"qty={message_params['tradeQuantity']} price={message_params['tradePrice']} "
                                f"exch_id={message_params['id']}")

                    tracked_order = self._order_tracker.all_updatable_orders.get(client_order_id)
                    if tracked_order is not None:
                        # NKC-1(b): repair the "UNKNOWN" placement sentinel from the WS report.
                        self._repair_unknown_exchange_order_id(tracked_order, message_params.get("id"))
                        # NKC-9: unknown statuses coerce to OPEN with a rate-limited WARNING.
                        reported_state = self._order_state_for_status(
                            message_params["status"], client_order_id, "ws")
                        new_state = self._state_unless_fills_missing(tracked_order, reported_state, message_params)
                        if new_state != reported_state:
                            # The status poll recovers the fills and finishes the order.
                            self._poll_notifier.set()
                        order_update = OrderUpdate(
                            trading_pair=tracked_order.trading_pair,
                            update_timestamp=message_params["updatedAt"] * 1e-3,
                            new_state=new_state,
                            client_order_id=client_order_id,
                            exchange_order_id=str(message_params["id"]),
                        )
                        self._order_tracker.process_order_update(order_update=order_update)
                        # Order lifecycle logging for cancel/fill completion
                        if reportType == "cancelled":
                            self._log_order_lifecycle(client_order_id, "CANCEL_CONFIRMED",
                                f"exch_id={message_params['id']}")
                        elif new_state == OrderState.FILLED:
                            self._log_order_lifecycle(client_order_id, "COMPLETED",
                                f"fully filled exch_id={message_params['id']}")

                # NOTE: if subscribeBalances / currentBalances / balanceUpdate stop working, the
                # connector falls back to REST balance polling via _update_balances() which runs
                # on the standard polling loop. See also: _subscribe_channels() in user stream
                # data source.
                elif event_type == "currentBalances":
                    if not self._balance_ws_confirmed:
                        self.logger().info(
                            "NonKYC private balance WebSocket: CONFIRMED (received currentBalances snapshot)"
                        )
                        self._balance_ws_confirmed = True
                    balance_entries = event_message.get("result", [])
                    for balance_entry in balance_entries:
                        asset_name = balance_entry["ticker"]
                        free_balance = self._less_creation_holds(asset_name, Decimal(balance_entry["available"]))
                        total_balance = Decimal(balance_entry["available"]) + Decimal(balance_entry["held"])
                        old_free = self._account_available_balances.get(asset_name, Decimal("0"))
                        old_total = self._account_balances.get(asset_name, Decimal("0"))
                        if free_balance != old_free or total_balance != old_total:
                            self.logger().debug(
                                f"NonKYC balance delta: source=currentBalances asset={asset_name} "
                                f"free {old_free}->{free_balance} total {old_total}->{total_balance}"
                            )
                        # Convergence check: was this asset recently pre-adjusted?
                        if asset_name in self._pre_adjusted_assets:
                            adjust_age = time.time() - self._pre_adjusted_assets[asset_name]
                            if adjust_age < 10.0:
                                delta = free_balance - old_free
                                if abs(delta) > Decimal("0.00000001"):
                                    self.logger().info(
                                        f"Balance pre-adjust convergence: {asset_name} "
                                        f"pre-adjusted={old_free:.8f} exchange={free_balance:.8f} "
                                        f"delta={delta:+.8f} age={adjust_age:.1f}s"
                                    )
                            del self._pre_adjusted_assets[asset_name]
                        self._account_available_balances[asset_name] = free_balance
                        self._account_balances[asset_name] = total_balance
                        self._balance_generations.pop(asset_name, None)

                elif event_type == "balanceUpdate":
                    balance_entry = event_message.get("params")
                    if not balance_entry:
                        self.logger().warning("Received balanceUpdate with empty params, skipping.")
                        continue
                    asset_name = balance_entry["ticker"]
                    free_balance = self._less_creation_holds(asset_name, Decimal(balance_entry["available"]))
                    total_balance = Decimal(balance_entry["available"]) + Decimal(balance_entry["held"])
                    old_free = self._account_available_balances.get(asset_name, Decimal("0"))
                    old_total = self._account_balances.get(asset_name, Decimal("0"))
                    if free_balance != old_free or total_balance != old_total:
                        self.logger().debug(
                            f"NonKYC balance delta: source=balanceUpdate asset={asset_name} "
                            f"free {old_free}->{free_balance} total {old_total}->{total_balance}"
                        )
                    # Convergence check: was this asset recently pre-adjusted?
                    if asset_name in self._pre_adjusted_assets:
                        adjust_age = time.time() - self._pre_adjusted_assets[asset_name]
                        if adjust_age < 10.0:
                            delta = free_balance - old_free
                            if abs(delta) > Decimal("0.00000001"):
                                self.logger().info(
                                    f"Balance pre-adjust convergence: {asset_name} "
                                    f"pre-adjusted={old_free:.8f} exchange={free_balance:.8f} "
                                    f"delta={delta:+.8f} age={adjust_age:.1f}s"
                                )
                        del self._pre_adjusted_assets[asset_name]
                    self._account_available_balances[asset_name] = free_balance
                    self._account_balances[asset_name] = total_balance
                    self._balance_generations.pop(asset_name, None)

                elif event_type == "activeOrders":
                    active_orders = event_message.get("result") or event_message.get("params") or []
                    if not isinstance(active_orders, list):
                        active_orders = []
                    for order_data in active_orders:  # before the others: an entry that cannot be read ends the next loop
                        self._order_shown_by(order_data)
                    for order_data in active_orders:
                        client_order_id = str(order_data.get("userProvidedId", ""))
                        tracked_order = self._order_tracker.all_updatable_orders.get(client_order_id)
                        if tracked_order is not None and await self._is_message_about(tracked_order, order_data):
                            # NKC-1(b) + NKC-9 (see the report branch above).
                            self._repair_unknown_exchange_order_id(tracked_order, order_data.get("id"))
                            reported_state = self._order_state_for_status(
                                order_data.get("status", ""), client_order_id, "ws")
                            new_state = self._state_unless_fills_missing(tracked_order, reported_state, order_data)
                            if new_state != reported_state:
                                self._poll_notifier.set()
                            order_update = OrderUpdate(
                                trading_pair=tracked_order.trading_pair,
                                update_timestamp=order_data.get("updatedAt", 0) * 1e-3,
                                new_state=new_state,
                                client_order_id=client_order_id,
                                exchange_order_id=str(order_data.get("id", "")),
                            )
                            self._order_tracker.process_order_update(order_update)

                # NKC-2: server error frames ({"id": N, "error": {...}}) used to fall through
                # every branch unlogged — a rejected subscription or failed request was
                # invisible. Catch-all WARNING, rate-limited to one per 30s window.
                elif "error" in event_message:
                    now = time.time()
                    if now - self._ws_error_frame_last_warn >= self._UNKNOWN_STATUS_WARN_INTERVAL_S:
                        self._ws_error_frame_last_warn = now
                        error = event_message.get("error") or {}
                        self.logger().warning(
                            f"NonKYC WS error frame (unhandled): id={event_message.get('id')} "
                            f"code={error.get('code') if isinstance(error, dict) else None} "
                            f"message={error.get('message') if isinstance(error, dict) else error}"
                        )

            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.logger().error(
                    "Unexpected error in user stream listener loop.",
                    exc_info=True
                )
                await self._sleep(5.0)

    async def _update_order_fills_from_trades(self) -> bool:
        """
        This is intended to be a backup measure to get filled events with trade ID for orders,
        in case Nonkyc's user stream events are not working.
        NOTE: It is not required to copy this functionality in other connectors.
        It finds the fills of all orders with one request, also of those that have finished. The status of a single
        order comes with the trades of that order, see _read_order_with_trades.
        The minimum poll interval for order status is 10 seconds.

        The watermark moves only when every page of the wanted time was read. Until then the next cycle asks for that
        time again.

        :return: False if trades of the wanted time are still unread. After a failed request the next cycle starts over.
            At the page bound the walk goes on in the next cycle and gets to every trade.
        """
        if not self._is_fills_poll_due():
            return True
        poll_timestamp = self.current_timestamp
        walk = self._fill_walk or self._new_fill_walk()
        # Kept for the next cycle only when the page bound ends this one. After a failed page or a cancelled task the
        # walk starts over, so that the newest trades are read in any case.
        self._fill_walk = None

        order_by_exchange_id_map = {}
        unidentified_orders = []
        fillable_orders = self._order_tracker.all_fillable_orders
        self._reported_executions = {order_id: quantity for order_id, quantity in self._reported_executions.items()
                                     if order_id in fillable_orders}
        self._misses = {order_id: misses for order_id, misses in self._misses.items() if order_id in fillable_orders}
        self._accepted_cancellations.intersection_update(fillable_orders)
        for order in fillable_orders.values():
            # NKC-1(c): never key the fill map under the "UNKNOWN" placement sentinel — a real trade's orderid can never
            # match it. The status poll asks for such an order by its client order id, and gets its trades with it.
            if order.exchange_order_id in self._NO_EXCHANGE_ORDER_ID:
                unidentified_orders.append(order)
            else:
                order_by_exchange_id_map[str(order.exchange_order_id)] = order
        self._hold_watermark(walk, unidentified_orders)

        # NKC-8: /account/trades IGNORES the symbol param and returns the GLOBAL account trade
        # list, so the previous per-pair fan-out fetched N identical copies of the same list
        # every cycle (20 weight each). Read it ONCE per cycle; attribution below is by orderid /
        # market.symbol — never a poll pair — so the dedupe makes this behavior-neutral.
        self.logger().debug(
            f"Polling for order fills (single global trades fetch covering "
            f"{len(self.trading_pairs or [])} trading pairs).")
        for _ in range(CONSTANTS.ACCOUNT_TRADES_MAX_PAGES_PER_CYCLE):
            try:
                trades = await self._read_account_trades_page(walk)
            except asyncio.CancelledError:
                raise
            except Exception as request_error:
                self.logger().network(
                    f"Error fetching account trades update: {request_error}.",
                    app_warning_msg="Failed to fetch trade updates for nonkyc."
                )
                return False
            for trade in trades:
                try:
                    await self._process_account_trade(trade, order_by_exchange_id_map)
                except asyncio.CancelledError:
                    raise
                except SQLAlchemyError as database_error:
                    # The row is good, but nobody can say now whether its fill is recorded. The watermark stays where it
                    # is, so the next cycle asks for the trade again.
                    self.logger().warning(
                        f"The recorded fills cannot be read, so the account trades are read again in the next polling "
                        f"cycle: {database_error!r}")
                    return False
                except Exception as row_error:
                    self._set_trade_row_aside(trade, row_error)
                    walk.names_every_order = walk.names_every_order and self._names_an_order(trade)
            # The id of an order can have been put in doubt since this poll began (see _doubt_exchange_order_id).
            self._hold_watermark(walk, [order for order in self._order_tracker.all_fillable_orders.values()
                                        if order.exchange_order_id == self.UNKNOWN_EXCHANGE_ORDER_ID])
            if walk.is_complete:
                self._last_trades_poll_nonkyc_timestamp = walk.watermark
                self._last_fills_poll_timestamp = poll_timestamp if math.isfinite(poll_timestamp) else 0.0
                self._fill_recovery_pending = False
                for misses in self._misses.values():
                    misses.trades_read = walk.names_every_order
                return True

        self._fill_walk = walk
        self.logger().info(
            f"Read {walk.skip} account trades so far. The older ones are read in the next polling cycle.")
        return False

    def _is_fills_poll_due(self) -> bool:
        if self._fill_recovery_pending or self._fill_walk is not None:
            return True

        def is_in_a_later_interval(interval: float) -> bool:
            return self.current_timestamp // interval > self._last_fills_poll_timestamp // interval

        return (is_in_a_later_interval(self.LONG_POLL_INTERVAL)
                or (bool(self.in_flight_orders) and is_in_a_later_interval(self.UPDATE_ORDER_STATUS_MIN_INTERVAL)))

    def _new_fill_walk(self) -> _TradeHistoryWalk:
        """The bulk walk from now back to the watermark. The first one after a start goes back at least six days, and to
        the creation of the oldest order that is not finished."""
        now = self._time_synchronizer.time()
        since = self._last_trades_poll_nonkyc_timestamp - CONSTANTS.ACCOUNT_TRADES_OVERLAP
        if self._fill_recovery_pending:
            starts = [now - CONSTANTS.ACCOUNT_TRADES_START_LOOKBACK]
            if self._last_trades_poll_nonkyc_timestamp > 0:
                starts.append(since)
            oldest_order = self._oldest_creation_time(self._order_tracker.all_updatable_orders.values())
            if oldest_order is not None:
                starts.append(oldest_order - CONSTANTS.ACCOUNT_TRADES_OVERLAP)
            since = min(starts)
        return _TradeHistoryWalk(since_ms=int(max(since, 0) * 1e3), watermark=now)

    def _hold_watermark(self, walk: _TradeHistoryWalk, unidentified_orders: Iterable[InFlightOrder]):
        """A trade of an order whose exchange id is not known looks like a trade of somebody else. The watermark stays
        behind the creation of such an order, so that its trades are read again once the id is known."""
        oldest_unidentified = self._oldest_creation_time(unidentified_orders)
        if oldest_unidentified is not None:
            walk.watermark = min(walk.watermark, oldest_unidentified)

    @staticmethod
    def _oldest_creation_time(orders: Iterable[InFlightOrder]) -> Optional[float]:
        creation_times = [order.creation_timestamp for order in orders]
        return min((created for created in creation_times
                    if isinstance(created, (int, float)) and math.isfinite(created) and created > 0),
                   default=None)

    async def _read_account_trades_page(self, walk: _TradeHistoryWalk) -> List[Any]:
        """Reads the next page of the walk. Raises if the request fails or if its answer is not a list."""
        params = {"since": walk.since_ms, "limit": CONSTANTS.ACCOUNT_TRADES_PAGE_LIMIT}
        if walk.skip > 0:
            params["skip"] = walk.skip
        page = await self._api_get(
            path_url=CONSTANTS.ACCOUNT_TRADES_PATH_URL,
            params=params,
            is_auth_required=True)
        if not isinstance(page, list):
            raise IOError(f"the answer of {CONSTANTS.ACCOUNT_TRADES_PATH_URL} is not a list but {type(page).__name__}")
        walk.skip += len(page)
        walk.is_complete = self._is_last_trades_page(page, walk.since_ms)
        return page

    @staticmethod
    def _is_last_trades_page(page: List[Any], since_ms: int) -> bool:
        if len(page) < CONSTANTS.ACCOUNT_TRADES_PAGE_LIMIT:
            return True
        times = []
        for trade in page:
            try:
                times.append(float(trade["timestamp"]))
            except (KeyError, TypeError, ValueError, OverflowError):
                continue  # the row itself is judged, and set aside, where the rows are applied
        # `since` already keeps older trades out. The newest time of the page decides and not the oldest, so that one
        # row with a wrong time cannot end the walk early.
        return bool(times) and max(times) < since_ms

    async def _process_account_trade(self, trade: Dict[str, Any], order_by_exchange_id_map: Dict[str, InFlightOrder]):
        """
        Attributes a trade to its OWN order (by orderid) / its OWN market (resolved from market.symbol) -- NEVER a
        poll pair -- and dedupes by trade id so each trade is processed exactly once. This eliminates both the
        cross-pair fill leak and the duplicate-fill re-insert. Raises if the row cannot be used.
        """
        exchange_order_id = self._read_id(trade, "orderid")
        if exchange_order_id not in order_by_exchange_id_map and exchange_order_id not in self._exchange_order_ids:
            return  # not an order of this bot: the account can be shared
        resolved_pair = await self._safe_resolve_trading_pair(trade)
        # Asked of the tracker and not of the map, which can be out of date by now: the tracker forgets a finished
        # order after 30 seconds, and an order can get its exchange id while the pages are read.
        tracked_order = self._order_tracker.all_fillable_orders_by_exchange_order_id.get(exchange_order_id)
        if tracked_order is not None:
            # The row shows that the exchange has the order, also if nothing is new in it or it cannot be used.
            self._misses.pop(tracked_order.client_order_id, None)
        trade_id = self._read_id(trade, "id")
        if self._is_trade_processed(trade_id):
            return
        if tracked_order is not None:
            # Fill for a currently-tracked order. The ORDER (not the poll pair) is
            # authoritative for the trading pair.
            self._order_tracker.process_trade_update(self._trade_update_from_row(trade, tracked_order, resolved_pair))
            # Tag fill source for provenance tracking
            tracked_order.fill_sources[trade_id] = "rest_poll"
            self._mark_trade_processed(trade_id)
            return

        # Fill for an order registered in the DB but no longer tracked. Recover it ONLY
        # for the trade's ACTUAL market (resolved from market.symbol) -- never fan it out
        # across every connector market, and never use the poll pair.
        if exchange_order_id not in self._exchange_order_ids:
            raise ValueError("its order is no longer tracked under this id, and not recorded either")
        if resolved_pair is None:
            raise ValueError("its market cannot be resolved")
        if self.is_confirmed_new_order_filled_event(trade_id, exchange_order_id, resolved_pair):
            _, quote_asset = split_hb_trading_pair(trading_pair=resolved_pair)
            price, quantity, fee, timestamp = self._read_trade_row(trade, quote_asset)
            if timestamp < self._last_trades_poll_nonkyc_timestamp - CONSTANTS.ACCOUNT_TRADES_OVERLAP:
                # Only the first poll after a start asks for trades this old. The saved watermark says that an earlier
                # poll has applied this one or set it aside; the list of processed trades has an end and may have
                # dropped it. To apply it again would report the fill twice. It is not put on that list again either,
                # because that would push a newer trade out.
                return
            client_order_id = self._exchange_order_ids[exchange_order_id]
            fill_details = TradeFillOrderDetails(
                market=self.display_name,
                exchange_trade_id=trade_id,
                symbol=resolved_pair)
            if self._is_fill_recorded(client_order_id, trade_id):
                # Neither the list of processed trades nor the newest fills that the recorder hands back reach this far:
                # both have an end, and the build before this one saves no watermark. Not put on the list, see above.
                self._current_trade_fills.add(fill_details)
                return
            side = str(trade["side"]).lower()
            if side not in (CONSTANTS.SIDE_BUY, CONSTANTS.SIDE_SELL):
                raise ValueError(f"its side is {side}")
            trade_type = TradeType.BUY if side == CONSTANTS.SIDE_BUY else TradeType.SELL
            self._current_trade_fills.add(fill_details)
            self.trigger_event(
                MarketEvent.OrderFilled,
                OrderFilledEvent(
                    timestamp=timestamp,
                    order_id=client_order_id,
                    trading_pair=resolved_pair,
                    trade_type=trade_type,
                    order_type=OrderType.LIMIT,
                    price=price,
                    amount=quantity,
                    trade_fee=TradeFeeBase.new_spot_fee(
                        fee_schema=self.trade_fee_schema(),
                        trade_type=trade_type,
                        flat_fees=[fee]
                    ),
                    exchange_trade_id=trade_id,
                    exchange_order_id=exchange_order_id
                ))
            self.logger().info(
                f"Recreating missing trade in TradeFill (pair={resolved_pair}): {trade}")
        # Recorded just now, or before by a request for its order alone. The poll after a restart must know it in both
        # cases, because the recorder hands only its newest fills back to the connector.
        self._mark_trade_processed(trade_id)

    def _is_fill_recorded(self, client_order_id: str, trade_id: str) -> bool:
        """Asks the database of the recorder for one fill. Only the recorder tells the connector about orders that the
        tracker does not know, so there is one whenever this matters. Raises if the trade is recorded for another
        order."""
        from hummingbot.connector.markets_recorder import MarketsRecorder
        from hummingbot.model.trade_fill import TradeFill

        recorder = MarketsRecorder._shared_instance
        if recorder is None:
            return False
        with recorder.sql_manager.get_new_session() as session:
            fills = session.query(TradeFill.order_id).filter(
                TradeFill.market == self.display_name, TradeFill.exchange_trade_id == trade_id)
            # First by the whole key. Without the order the database has to search all fills of this exchange, which is
            # needed only for the few that are about to be recorded.
            if fills.filter(TradeFill.order_id == client_order_id).first() is not None:
                return True
            other_fill = fills.first()
        if other_fill is not None:
            raise ValueError(f"it is recorded for the order {other_fill.order_id} already")
        return False

    @staticmethod
    def _read_id(data: Dict[str, Any], field: str) -> str:
        """Returns the id of a trade or an order. Raises if there is none, or if it is anything but a text or a whole
        number: a list or an object can be turned into a text too, and one trade would then count as two."""
        value = data[field]
        if isinstance(value, bool) or not isinstance(value, (str, int)) or not str(value).strip():
            raise ValueError(f"its {field} is {value!r}")
        return str(value)

    @staticmethod
    def _read_text(data: Dict[str, Any], field: str) -> str:
        """Returns the text in a field of an answer. Raises if there is none."""
        value = data[field]
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"its {field} is {value!r}")
        return value

    @classmethod
    def _names_an_order(cls, trade: Any) -> bool:
        """False if a row of the account trades does not say whose trade it is. It can be the trade of any order then."""
        try:
            return bool(cls._read_id(trade, "orderid"))
        except (KeyError, TypeError, ValueError):
            return False

    async def _check_names_order(self, order: InFlightOrder, order_data: Dict[str, Any]):
        """
        Raises if an answer or message that was taken for this order names another one, or none. It must not be used in
        part then: a fill would reach the wrong order, and the right one would never get it, because its trade would
        count as processed.

        An answer or message that names this order also shows that the exchange has it. So the requests that did not find
        it count no more, also if nothing else is new in it.
        """
        client_order_id = order_data.get("userProvidedId")
        names_client_order_id = client_order_id not in (None, "")
        if names_client_order_id and str(client_order_id) != order.client_order_id:
            raise ValueError(f"it names the client order id {client_order_id}")
        exchange_order_id = await self._read_exchange_order_id(order, order_data)
        known_id = order.exchange_order_id
        if known_id in self._NO_EXCHANGE_ORDER_ID and not names_client_order_id:
            raise ValueError(f"it names the exchange order id {exchange_order_id}, and nobody knows whose that is")
        if known_id in (*self._NO_EXCHANGE_ORDER_ID, exchange_order_id):
            self._misses.pop(order.client_order_id, None)
            return
        if names_client_order_id and order.client_order_id in self._order_tracker.all_updatable_orders:
            self._doubt_exchange_order_id(order, exchange_order_id)
        raise ValueError(f"it names the exchange order id {exchange_order_id} and not {known_id}")

    async def _read_exchange_order_id(self, order: InFlightOrder, order_data: Dict[str, Any]) -> str:
        """Returns the exchange id that an answer or message about this order names. Raises if there is none, if it is
        the id of another order, or if the market is another one."""
        exchange_order_id = self._read_id(order_data, "id")
        if exchange_order_id != order.exchange_order_id:
            other_order = self._order_tracker.all_fillable_orders_by_exchange_order_id.get(exchange_order_id)
            owner = (other_order.client_order_id if other_order is not None
                     else self._exchange_order_ids.get(exchange_order_id, order.client_order_id))
            if owner != order.client_order_id:
                raise ValueError(f"its exchange order id {exchange_order_id} belongs to the order {owner}")
        if self.trading_pair_symbol_map_ready():
            trading_pair = await self._safe_resolve_trading_pair(order_data)
            if trading_pair is not None and trading_pair != order.trading_pair:
                raise ValueError(f"its market {trading_pair} is not the {order.trading_pair} of the order")
        return exchange_order_id

    async def _is_message_about(self, order: InFlightOrder, message: Dict[str, Any]) -> bool:
        """False if a message of the stream with the client id of this order cannot be about it. It is ignored with a
        log line then, and the polls bring what it had to say."""
        try:
            await self._check_names_order(order, message)
        except Exception as reason:
            self.logger().warning(
                f"Message of the stream about order {order.client_order_id} ignored ({reason!r}): {message}")
            self._poll_notifier.set()
            return False
        return True

    @staticmethod
    def _read_finite_number(data: Dict[str, Any], field: str) -> Decimal:
        """Returns the number in a field of an answer. Raises if there is none, or if it is anything but a number or a
        text with one. Decimal takes True and "NaN" too."""
        value = data.get(field)
        if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
            raise ValueError(f"its {field} is {value!r}")
        number = Decimal(str(value))
        if not number.is_finite():
            raise ValueError(f"its {field} is {value!r}")
        return number

    @classmethod
    def _read_number(cls, data: Dict[str, Any], field: str) -> Decimal:
        """Returns the number in a field of a trade. Raises if there is none, if it is anything but a number or a text
        with one, or if the database cannot hold it: the order would have such a fill, and no record of it."""
        number = cls._read_finite_number(data, field)
        if abs(number) > cls._MAX_RECORDED_NUMBER:
            raise ValueError(f"its {field} is {data[field]!r}")
        return number

    @classmethod
    def _read_trade_row(cls, trade: Dict[str, Any], quote_asset: str) -> Tuple[Decimal, Decimal, TokenAmount, float]:
        """Returns the price, the quantity, the fee and the time in seconds. Raises if one is missing or cannot be
        right."""
        price = cls._read_number(trade, "price")
        quantity = cls._read_number(trade, "quantity")
        time_ms = cls._read_number(trade, "timestamp")
        if price <= 0 or quantity <= 0 or time_ms <= 0:
            raise ValueError(f"its price is {price}, its quantity {quantity} and its time {time_ms}")
        fee_token, fee_amount = cls._extract_fee_token_and_amount(trade, quote_asset)
        return price, quantity, TokenAmount(amount=fee_amount, token=fee_token), float(time_ms) * 1e-3

    def _trade_update_from_report(self, report: Dict[str, Any], order: InFlightOrder) -> Optional[TradeUpdate]:
        """The fill of the order that a trade report of the stream describes. None if the report cannot be used, for
        example because it has no fee: it is set aside, and the fill poll takes the trade from the account trades."""
        trade = {
            **report,
            "id": report.get("tradeId"),
            "orderid": report.get("id"),
            "price": report.get("tradePrice"),
            "quantity": report.get("tradeQuantity"),
            "timestamp": report.get("updatedAt"),  # nobody has seen yet in which form `tradeTime` comes
        }
        try:
            return self._trade_update_from_row(trade, order, resolved_pair=None, source_channel="ws")
        except Exception as row_error:
            self._set_trade_row_aside(trade, row_error)
            self._poll_notifier.set()
            return None

    def _trade_update_from_row(self,
                               trade: Dict[str, Any],
                               order: InFlightOrder,
                               resolved_pair: Optional[str],
                               unapplied_quantity: Decimal = Decimal("0"),
                               source_channel: str = "rest_poll") -> TradeUpdate:
        """
        The fill of the order that the trade row describes. Raises if the row cannot be used.

        :param resolved_pair: the market of the row, None if it cannot be resolved
        :param unapplied_quantity: the quantity of the fills of this order that were read but not applied yet
        """
        # Never attribute a trade to the wrong market.
        if resolved_pair is not None and resolved_pair != order.trading_pair:
            raise ValueError(f"its market {resolved_pair} is not the {order.trading_pair} of its order")
        _, quote_asset = split_hb_trading_pair(trading_pair=order.trading_pair)
        price, quantity, fee, timestamp = self._read_trade_row(trade, quote_asset)
        trade_id = self._read_id(trade, "id")
        # The tracker would keep a quantity that is too large for good. A trade it already has changes nothing. The
        # unit of the amount of a market buy is not verified, so such an order gives no bound.
        if trade_id not in order.order_fills:
            # The tracker compares a trade only with the fills of its own order. The list has an end, the fills of the
            # orders it still knows are complete.
            if self._is_trade_processed(trade_id) or any(
                    trade_id in other.order_fills for other in self._order_tracker.all_fillable_orders.values()):
                raise ValueError("it is recorded for another order already")
            executed = order.executed_amount_base + unapplied_quantity + quantity
            is_market_buy = order.order_type is OrderType.MARKET and order.trade_type is TradeType.BUY
            if self._is_more(executed, order.amount, order.trading_pair) and not is_market_buy:
                raise ValueError(f"with its quantity {quantity} the fills add up to {executed}, "
                                 f"but the amount of the order is {order.amount}")
        # Derive maker/taker from side vs triggeredBy
        side = str(trade.get("side", "")).lower()
        triggered_by = str(trade.get("triggeredBy", "")).lower()
        return TradeUpdate(
            trade_id=trade_id,
            client_order_id=order.client_order_id,
            exchange_order_id=self._read_id(trade, "orderid"),
            trading_pair=order.trading_pair,
            fee=TradeFeeBase.new_spot_fee(
                fee_schema=self.trade_fee_schema(),
                trade_type=order.trade_type,
                percent_token=fee.token,
                flat_fees=[fee]
            ),
            fill_base_amount=quantity,
            fill_quote_amount=quantity * price,
            fill_price=price,
            fill_timestamp=timestamp,
            is_taker=(side == triggered_by) if (side and triggered_by) else True,
            received_timestamp_ms=int(time.time() * 1e3),
            source_channel=source_channel,
        )

    def _set_trade_row_aside(self, trade: Any, reason: Exception):
        """Logs a trade row that cannot be used, once. It is not marked as processed: if a later answer has it in order,
        it is applied then, and until then the order it belongs to does not finish."""
        row_key = str(trade["id"]) if isinstance(trade, dict) and trade.get("id") else repr(trade)
        if row_key in self._trade_rows_set_aside:
            return
        if len(self._trade_rows_set_aside) >= self._PROCESSED_TRADE_IDS_MAX:
            self._trade_rows_set_aside.clear()
        self._trade_rows_set_aside.add(row_key)
        self.logger().warning(f"Account trade set aside, it cannot be recorded ({repr(reason)}): {trade}")

    def _is_more(self, quantity: Decimal, other: Decimal, trading_pair: str) -> bool:
        """True if the first quantity is larger. A difference below the smallest quantity step, or from about the 15th
        digit on, is none."""
        difference = quantity - other
        trading_rule = self._trading_rules.get(trading_pair)
        quantity_step = trading_rule.min_base_amount_increment if trading_rule is not None else Decimal("0")
        return difference > quantity * Decimal("1e-14") and difference >= quantity_step

    def _note_reported_execution(self, order: InFlightOrder, order_data: Dict[str, Any]) -> Optional[Decimal]:
        """Returns the executed quantity that the answer or message names, None if it names none. The largest one of the
        order is kept. One above the amount of the order cannot be right, and is not kept: it would hold the order open
        for good."""
        try:
            executed = Decimal(str(order_data["executedQuantity"]))
        except (KeyError, TypeError, InvalidOperation):
            return None
        if not executed.is_finite():
            return None
        largest = self._reported_executions.get(order.client_order_id)
        if (largest is None or executed > largest) and not self._is_more(executed, order.amount, order.trading_pair):
            self._reported_executions[order.client_order_id] = executed
        return executed

    async def _note_reported_executions(self, orders: List[Any]):
        """Keeps what a list of orders says about the executed quantity of the orders of this bot. After a restart or a
        reconnect it can be the first to say that fills are missing, and the end of the order need not say it again."""
        for order_data in orders:
            order = self._order_shown_by(order_data)
            if order is None:
                continue
            try:
                await self._check_names_order(order, order_data)
                self._note_reported_execution(order, order_data)
            except Exception as reason:
                self.logger().debug(f"Skipping an entry of a list of orders ({reason!r}): {order_data}")

    def _order_shown_by(self, order_data: Any) -> Optional[InFlightOrder]:
        """
        The order of this bot that a message, or an entry of a list, has one of the two ids of, None if there is none.
        That id alone is a sign that the exchange has the order, so the requests that did not find it count no more. The
        rest of the entry need not be readable for that, and it is not judged here.
        """
        for field, orders in (("userProvidedId", self._order_tracker.all_updatable_orders),
                              ("id", self._order_tracker.all_updatable_orders_by_exchange_order_id)):
            try:
                order = orders.get(self._read_id(order_data, field))
            except (KeyError, TypeError, ValueError):
                continue
            if order is not None:
                self._misses.pop(order.client_order_id, None)
                return order
        return None

    def _are_fills_missing(self, order: InFlightOrder, new_state: OrderState, order_data: Dict[str, Any]) -> bool:
        """True if the exchange calls the order finished and says, or has said before, that more of it was executed than
        its recorded fills add up to."""
        executed = self._note_reported_execution(order, order_data)
        if new_state not in self._FINAL_ORDER_STATES:
            return False
        if executed is None and new_state == OrderState.FILLED:
            executed = order.amount
        reported_before = self._reported_executions.get(order.client_order_id)
        if reported_before is not None and (executed is None or reported_before > executed):
            executed = reported_before
        # None if the exchange has never said how much was executed.
        return executed is not None and self._is_more(executed, order.executed_amount_base, order.trading_pair)

    def _state_unless_fills_missing(
            self, order: InFlightOrder, new_state: OrderState, order_data: Dict[str, Any]) -> OrderState:
        """An order is not finished while its recorded fills are smaller than what the exchange says was executed. It
        stays open then, and every status poll asks for its trades again."""
        warn_key = f"missing-fills:{order.client_order_id}"
        if not self._are_fills_missing(order, new_state, order_data):
            if new_state in self._FINAL_ORDER_STATES:
                self._unknown_status_last_warn.pop(warn_key, None)
            return new_state
        now = time.time()
        if now - self._unknown_status_last_warn.get(warn_key, 0.0) >= self._UNKNOWN_STATUS_WARN_INTERVAL_S:
            self._unknown_status_last_warn[warn_key] = now
            self.logger().warning(
                f"NonKYC reports order {order.client_order_id} as {new_state.name} with an executed quantity of "
                f"{order_data.get('executedQuantity')} (largest one reported: "
                f"{self._reported_executions.get(order.client_order_id)}), but its recorded fills add up to "
                f"{order.executed_amount_base}. The order stays open until the missing fills are recorded.")
        return OrderState.PARTIALLY_FILLED

    async def _read_order_with_trades(self, order: InFlightOrder) -> Tuple[Dict[str, Any], List[TradeUpdate]]:
        """
        Asks the exchange for one order and all its trades. There is no other request about a single order. The exchange
        takes its own id and the client order id, so an order is found also while its exchange id is not known.

        Raises if the answer cannot be used. Nothing is booked here: the caller applies the trades, and only then the
        state. The orderly end of a request that does not find the order is the error with code 20002.
        """
        asked_id = order.exchange_order_id
        if asked_id in self._NO_EXCHANGE_ORDER_ID:
            asked_id = order.client_order_id
        try:
            order_data = await self._api_get(
                path_url=f"{CONSTANTS.ORDER_WITH_TRADES_PATH_URL}/{asked_id}",
                is_auth_required=True,
                limit_id=CONSTANTS.ORDER_WITH_TRADES_PATH_URL)
            if web_utils.read_error_code(order_data) is not None:
                raise IOError(f"The exchange has answered with an error. Error: {json.dumps(order_data)}")
            await self._check_names_order(order, order_data)
            self._check_order_fields(order_data)
        except Exception as error:
            if not self._is_order_not_found_during_status_update_error(status_update_exception=error):
                self._misses.pop(order.client_order_id, None)  # only answers in a row count that do not find the order
            raise

        # Nothing waits from here on until the caller has applied the trades. So no other fill of the order comes in
        # between, and the quantities can be compared with what is left of it.
        trade_updates: Dict[str, TradeUpdate] = {}
        for row in order_data["trades"]:
            try:
                # The row reader takes the rows of /account/trades. The same trades have two fields less here.
                trade = {**row, "orderid": order_data["id"], "timestamp": row["createdAt"]}
                if self._read_id(trade, "id") in trade_updates:
                    continue
                self._check_trade_fields(row)
                unapplied_quantity = sum(
                    (update.fill_base_amount for trade_id, update in trade_updates.items()
                     if trade_id not in order.order_fills), Decimal("0"))
                trade_update = self._trade_update_from_row(trade, order, order.trading_pair, unapplied_quantity)
                trade_updates[trade_update.trade_id] = trade_update
            except Exception as row_error:
                self._set_trade_row_aside(row, row_error)
        return order_data, list(trade_updates.values())

    @classmethod
    def _check_order_fields(cls, order_data: Dict[str, Any]):
        """Raises if an answer about one order is without one of the published fields (upgrade/NONKYC_CONTRACT.md), or has
        one of another type. All or nothing: such an answer is damaged, and it is not used in part."""
        cls._read_id(order_data, "userProvidedId")
        cls._read_id(order_data["market"], "id")
        cls._read_text(order_data["market"], "symbol")
        for field in ("side", "type", "status"):
            cls._read_text(order_data, field)
        for field in ("quantity", "executedQuantity", "remainQuantity", "createdAt", "updatedAt"):
            cls._read_number(order_data, field)
        if order_data["price"] is not None or order_data["type"].lower() != "market":  # a market order needs no price
            cls._read_number(order_data, "price")
        if not isinstance(order_data["isActive"], bool) or not isinstance(order_data["trades"], list):
            raise ValueError(f"its isActive is {order_data['isActive']!r}, its trades are {order_data['trades']!r}")

    @classmethod
    def _check_trade_fields(cls, row: Dict[str, Any]):
        """The same for a trade in such an answer. The other fields that the row reader takes the fill from are checked
        there."""
        for field in ("side", "triggeredBy"):  # maker or taker
            cls._read_text(row, field)
        for field in ("fee", "totalWithFee", "updatedAt"):  # the row reader skips `fee` if the alternate one was paid
            cls._read_number(row, field)
        missing_fields = [field for field in ("alternateFeeAsset", "alternateFee") if field not in row]
        if missing_fields:
            raise ValueError(f"it has no {missing_fields}")
        if row["alternateFee"] not in (None, ""):  # there is none if the fee was paid in the quote asset
            cls._read_number(row, "alternateFee")

    async def _all_trade_updates_for_order(self, order: InFlightOrder) -> List[TradeUpdate]:
        # Skip per-order fill fetching if bulk _update_order_fills_from_trades()
        # already read everything this cycle. The flag is cleared after the polling cycle.
        if self._bulk_fills_fetched_this_cycle:
            return []
        _, trade_updates = await self._read_order_with_trades(order)
        return trade_updates

    async def _update_orders_fills(self, orders: List[InFlightOrder]):
        fills_before = {order.client_order_id: set(order.order_fills) for order in orders}
        try:
            await super()._update_orders_fills(orders)
        finally:
            for order in orders:
                self._mark_new_fills_processed(order, fills_before[order.client_order_id])

    def _mark_new_fills_processed(self, order: InFlightOrder, fills_before: set):
        """After a request for the trades of one order: no other order may get them any more. The old fills are left
        out, because one that has left the list already would push a newer one out of it."""
        for trade_id in order.order_fills:
            if trade_id not in fills_before:
                self._mark_trade_processed(trade_id)

    async def _update_order_status(self):
        # The status of an active order comes with its trades. Only the others have to be asked for theirs.
        active_orders = self._order_tracker.active_orders
        await self._update_orders_fills([order for order_id, order in self._order_tracker.all_fillable_orders.items()
                                         if order_id not in active_orders])
        await self._update_orders()

    async def _update_lost_orders_status(self):
        await self._update_lost_orders()  # here too the trades come with the status

    async def _update_orders_with_error_handler(self, orders: List[InFlightOrder], error_handler: Callable):
        if self._request_gate.is_key_blocked:
            if not orders or not self._request_gate.may_ask_for_an_order:
                return
            self._status_turn += 1
            orders = [orders[self._status_turn % len(orders)]]
        await super()._update_orders_with_error_handler(orders, error_handler)

    def _repair_unknown_exchange_order_id(self, tracked_order: InFlightOrder, exchange_order_id: Any) -> None:
        """NKC-1(b): overwrite the "UNKNOWN" placement sentinel with the real exchange id carried by
        a later WS/REST update. InFlightOrder.update_with_order_update only repairs a None id, so
        the sentinel would otherwise stick forever and keep poisoning the REST status poll.

        A None id is set here too. The tracker sets it only later, in a task of its own, and never for a lost order.
        Until then nobody could see that the next message, or the answer to the creation, names another id."""
        if exchange_order_id is None:
            return
        exchange_order_id = str(exchange_order_id)
        if not exchange_order_id or exchange_order_id == self.UNKNOWN_EXCHANGE_ORDER_ID:
            return
        known_id = tracked_order.exchange_order_id
        if known_id in self._NO_EXCHANGE_ORDER_ID:
            tracked_order.update_exchange_order_id(exchange_order_id)
            if known_id is not None:
                # The recorder tells the connector about an order when it is created, and this one was created without
                # its id. A trade that comes after the tracker has forgotten the order would look like one of somebody
                # else.
                self._exchange_order_ids[exchange_order_id] = tracked_order.client_order_id
                self.logger().info(
                    f"Repaired exchange order id for {tracked_order.client_order_id}: "
                    f"{known_id!r} -> {exchange_order_id}")
        self._settle_creation_holds()

    def _doubt_exchange_order_id(self, order: InFlightOrder, other_id: str):
        """Two sources name different exchange ids for the order, and nobody can say which of them is wrong. With a
        wrong id every right message would be ignored, and trades of another order would be taken for its own. So the id
        counts as unknown again: it is looked up by the client order id, unless the next message names it before."""
        self.logger().warning(
            f"Order {order.client_order_id} has the exchange order id {order.exchange_order_id}, but {other_id} is "
            f"named for it too. The id is looked up by the client order id.")
        if self._exchange_order_ids.get(order.exchange_order_id) == order.client_order_id:
            del self._exchange_order_ids[order.exchange_order_id]
        self._misses.pop(order.client_order_id, None)  # whatever its id is, the exchange has just named the order
        order.update_exchange_order_id(self.UNKNOWN_EXCHANGE_ORDER_ID)

    async def _exchange_order_id_after_creation(self, order: InFlightOrder, answer: Dict[str, Any]) -> str:
        """The exchange id of the order once its creation is answered. A message of the stream can have come first and
        named another id, and the answer can name none, or the one of another order."""
        try:
            exchange_order_id = await self._read_exchange_order_id(order, answer)
            if order.exchange_order_id in (*self._NO_EXCHANGE_ORDER_ID, exchange_order_id):
                self._repair_unknown_exchange_order_id(order, exchange_order_id)
                self._note_reported_execution(order, answer)
            else:
                self._doubt_exchange_order_id(order, exchange_order_id)
        except Exception as reason:
            self.logger().warning(
                f"The answer to the creation of order {order.client_order_id} does not say its exchange order id "
                f"({reason!r}): {answer}")
        return order.exchange_order_id or self.UNKNOWN_EXCHANGE_ORDER_ID

    def _order_state_for_status(self, raw_status: Any, client_order_id: Optional[str], source: str) -> OrderState:
        """NKC-9: map a NonKYC status string to an OrderState. Unknown statuses coerce to OPEN
        (fail-open on state: never silently terminalize an order on an unrecognized spelling) with
        a rate-limited WARNING; repeated unknown REST statuses for the same order additionally
        trigger a reconciliation log."""
        new_state = CONSTANTS.ORDER_STATE.get(raw_status)
        if new_state is not None:
            if client_order_id is not None:
                self._unknown_status_counts.pop(client_order_id, None)
            return new_state
        now = time.time()
        warn_key = f"{source}:{raw_status}"
        if now - self._unknown_status_last_warn.get(warn_key, 0.0) >= self._UNKNOWN_STATUS_WARN_INTERVAL_S:
            self._unknown_status_last_warn[warn_key] = now
            self.logger().warning(
                f"Unknown order status '{raw_status}' from NonKYC {source} update"
                f"{f' for order {client_order_id}' if client_order_id else ''} — treating as OPEN.")
        if source == "rest" and client_order_id is not None:
            count = self._unknown_status_counts.get(client_order_id, 0) + 1
            self._unknown_status_counts[client_order_id] = count
            if count >= 2:
                recon_key = f"reconcile:{client_order_id}"
                if now - self._unknown_status_last_warn.get(recon_key, 0.0) >= self._UNKNOWN_STATUS_WARN_INTERVAL_S:
                    self._unknown_status_last_warn[recon_key] = now
                    self.logger().warning(
                        f"Order {client_order_id} has returned unknown status '{raw_status}' {count} "
                        f"consecutive times via REST — its local state may be stale; reconcile it "
                        f"manually against the exchange.")
        return OrderState.OPEN

    async def _request_order_status(self, tracked_order: InFlightOrder) -> OrderUpdate:
        """Asks for the order, records its trades, and returns its state. In this order: a state that ends the order is
        returned only if the recorded fills add up to what the exchange says was executed."""
        order_data, trade_updates = await self._read_order_with_trades(tracked_order)
        # NKC-1(b): the answer carries the real exchange id — repair the sentinel so later polls/cancels use it.
        self._repair_unknown_exchange_order_id(tracked_order, order_data["id"])
        fills_before = set(tracked_order.order_fills)
        for trade_update in trade_updates:
            self._order_tracker.process_trade_update(trade_update)
        self._mark_new_fills_processed(tracked_order, fills_before)
        return self._order_update_from_answer(tracked_order, order_data)

    def _order_update_from_answer(self, tracked_order: InFlightOrder, order_data: Dict[str, Any]) -> OrderUpdate:
        """What an answer about this order says about its state."""
        new_state = self._order_state_for_status(order_data["status"], tracked_order.client_order_id, "rest")
        return OrderUpdate(
            client_order_id=tracked_order.client_order_id,
            exchange_order_id=str(order_data["id"]),
            trading_pair=tracked_order.trading_pair,
            update_timestamp=float(self._read_number(order_data, "updatedAt")) * 1e-3,
            new_state=self._state_unless_fills_missing(tracked_order, new_state, order_data),
        )

    # --- "Order not found" ------------------------------------------------------------------------

    async def _handle_update_error_for_active_order(self, order: InFlightOrder, error: Exception):
        if self._is_order_not_found_during_status_update_error(status_update_exception=error):
            await self._handle_order_not_found(order, error)
        else:
            await super()._handle_update_error_for_active_order(order, error)

    async def _handle_update_error_for_lost_order(self, order: InFlightOrder, error: Exception):
        if self._is_order_not_found_during_status_update_error(status_update_exception=error):
            await self._handle_order_not_found(order, error)
        else:
            await super()._handle_update_error_for_lost_order(order, error)

    async def _handle_order_not_found(self, order: InFlightOrder, error: Exception):
        """The status request says "Order not found". That alone ends no order, see _end_of_missing_order."""
        client_order_id = order.client_order_id
        try:
            final_state = await self._end_of_missing_order(order)
        except asyncio.CancelledError:
            raise
        except Exception as reason:
            self._misses.pop(client_order_id, None)  # only misses in a row count
            self._warn_about_missing_order(order, f"{type(reason).__name__} {reason}")
            return
        if final_state is None or client_order_id not in self._order_tracker.all_updatable_orders:
            return
        self._settle_creation_holds(ended_order_id=client_order_id)
        self._misses.pop(client_order_id, None)
        self._unknown_status_last_warn.pop(f"not-found:{client_order_id}", None)
        self.logger().warning(
            f"Order {client_order_id} ({order.exchange_order_id}) has ended as {final_state.name}: the exchange does "
            f"not find it, it is not among the active orders, and its trades add up to {order.executed_amount_base} "
            f"of {order.amount}.")
        if final_state == OrderState.FILLED:
            self._order_tracker.process_order_update(OrderUpdate(
                client_order_id=client_order_id,
                exchange_order_id=order.exchange_order_id,
                trading_pair=order.trading_pair,
                update_timestamp=self._time_synchronizer.time(),
                new_state=final_state,
            ))
        else:
            self._update_order_after_failure(client_order_id, order.trading_pair, exception=error)

    async def _end_of_missing_order(self, order: InFlightOrder) -> Optional[OrderState]:
        """
        The exchange says "Order not found" of an order that never existed, and also of one that it cannot find at the
        moment. So the order has ended only after three misses in a row, the first of them five minutes after the
        creation and the last one five minutes after the first, and only if neither the active orders nor the bulk poll
        of the trades show it.

        :return: the state in which the order has ended, None if it may still be live. Raises if the list of the active
            orders cannot be used, or if the order is known to have fills: the count of the misses starts over then.
        """
        client_order_id = order.client_order_id
        if client_order_id in self._creations_in_progress:
            return None  # the exchange may not even have the request
        # Nothing more can come of an order that has filled. The unit of the amount of a market buy is not verified.
        is_market_buy = order.order_type is OrderType.MARKET and order.trade_type is TradeType.BUY
        if (order.executed_amount_base > 0 and not is_market_buy
                and not self._is_more(order.amount, order.executed_amount_base, order.trading_pair)):
            return OrderState.FILLED

        misses = self._misses.setdefault(client_order_id, _Misses())
        started = self._time_synchronizer.time()
        active_order = await self._find_active_order(order)
        if active_order is not None:
            await self._check_names_order(order, active_order)
            self._repair_unknown_exchange_order_id(order, active_order["id"])
            self._order_tracker.process_order_update(self._order_update_from_answer(order, active_order))
            return None
        if self._are_fills_missing(order, OrderState.FAILED, {}):
            raise ValueError(
                f"the exchange has reported an executed quantity of {self._reported_executions.get(client_order_id)}, "
                f"but the recorded fills add up to {order.executed_amount_base}")

        if order.executed_amount_base > 0:
            # The exchange had the order, so "not found" is wrong. Only an answer about the order says what became of
            # the rest.
            raise ValueError(f"it exists, because {order.executed_amount_base} of it has filled")
        if self._misses.get(client_order_id) is not misses:
            return None  # an answer or message has named the order while the list was asked for
        created = self._oldest_creation_time([order]) or 0.0
        if started >= max(misses.not_before, created + CONSTANTS.ORDER_NOT_FOUND_MIN_SECONDS):
            if misses.count == 0:
                misses.first, misses.trades_read = started, False
            misses.count += 1
            if (misses.count >= CONSTANTS.ORDER_NOT_FOUND_MIN_MISSES and misses.trades_read
                    and started - misses.first >= CONSTANTS.ORDER_NOT_FOUND_MIN_SECONDS):
                return OrderState.FAILED
        self._warn_about_missing_order(order, f"{misses.count} misses in a row count so far")
        return None

    def _warn_about_missing_order(self, order: InFlightOrder, reason: str):
        warn_key = f"not-found:{order.client_order_id}"
        now = time.time()
        if now - self._unknown_status_last_warn.get(warn_key, 0.0) >= self._UNKNOWN_STATUS_WARN_INTERVAL_S:
            self._unknown_status_last_warn[warn_key] = now
            self.logger().warning(
                f"NonKYC does not find order {order.client_order_id} ({order.exchange_order_id}), but that does not prove "
                f"yet that it has ended ({reason}). The order is kept.")

    async def _read_active_orders(self) -> Tuple[List[Any], bool]:
        """
        Asks for the active orders of the whole account. Everybody who needs the list gets it here. It cannot be paged,
        so all of them are asked for at once.

        :return: the entries, which nobody has checked, and False if there may be more of them: the list is as long as
            the limit. Raises if the answer is not a list.
        """
        entries = await self._api_get(
            path_url=CONSTANTS.ACCOUNT_ORDERS_PATH_URL,
            params={"status": "active", "limit": CONSTANTS.ACCOUNT_ORDERS_LIMIT},
            is_auth_required=True)
        if not isinstance(entries, list):
            raise IOError(f"the answer of {CONSTANTS.ACCOUNT_ORDERS_PATH_URL} is not a list but {type(entries).__name__}")
        return entries, len(entries) < CONSTANTS.ACCOUNT_ORDERS_LIMIT

    async def _find_active_order(self, order: InFlightOrder) -> Optional[Dict[str, Any]]:
        """Returns the entry of the order in the list of the active orders of the account, None if it is not active.
        Raises if the list cannot say so: it may be incomplete, or an entry of it cannot be read."""
        entries, is_complete = await self._read_active_orders()
        active_order, other_entries = None, []
        for entry in entries:
            try:
                has_client_order_id = entry["userProvidedId"] not in (None, "")
                if (self._read_id(entry, "id") == order.exchange_order_id
                        or has_client_order_id and self._read_id(entry, "userProvidedId") == order.client_order_id):
                    active_order = active_order or entry
                else:
                    other_entries.append(entry)
            except (KeyError, TypeError, ValueError) as reason:
                self.logger().debug(f"An entry of the active orders cannot be read ({reason!r}): {entry}")
                is_complete = False
                other_entries.append(entry)
        # The list can also show another order that was not found before. The caller judges the entry of this one.
        await self._note_reported_executions(other_entries)
        if active_order is not None:
            return active_order
        if not is_complete:
            raise ValueError("the list of active orders may be incomplete")
        return None

    def balance_generation(self, asset: str) -> Optional[float]:
        """Only REST has a request time. A stream update replaces that asset with an undated balance."""
        return self._balance_generations.get(asset)

    def _discard_newer_balance_generation(self, asset: str, started: float):
        # A late poll can overwrite even just the total without qualifying to publish its own time.
        if self._balance_generations.get(asset, started) > started:
            del self._balance_generations[asset]

    async def _update_balances(self):

        local_asset_names = set(self._account_balances.keys())
        remote_asset_names = set()

        # NKC-4: request-start reference for the pre-adjust freshness check below. Uses time.time()
        # (not monotonic) because _pre_adjusted_assets timestamps come from time.time().
        poll_start_time = time.time()
        self._balance_requests += 1
        request = self._balance_requests
        t_start = time.monotonic()
        balances = await self._api_get(
            path_url=CONSTANTS.USER_BALANCES_PATH_URL,
            is_auth_required=True)
        t_elapsed = (time.monotonic() - t_start) * 1000
        self._record_api_latency("balances", t_elapsed)
        if not isinstance(balances, list):  # an empty object would look like an account without any asset
            raise IOError(
                f"the answer of {CONSTANTS.USER_BALANCES_PATH_URL} is not a list but {type(balances).__name__}")
        self.logger().debug(f"REST latency: balances -> {t_elapsed:.0f}ms ({len(balances)} assets)")
        if t_elapsed > 3000:
            self.logger().warning(f"REST SLOW: balance poll took {t_elapsed:.0f}ms")
        if request < self._oldest_usable_balance_request:
            # It can still call the funds of an order available whose hold has ended with a later answer.
            self.logger().debug("Ignoring a balance answer that is older than the one that was used last.")
            return
        # Before anything is taken from the answer: one entry that cannot be read makes all of it unusable.
        for balance_entry in balances:
            self._read_text(balance_entry, "asset")
            for field in ("available", "held"):
                self._read_finite_number(balance_entry, field)

        reconciliation_diffs = []
        applied = set()
        for balance_entry in balances:
            asset_name = balance_entry["asset"]
            # NonKYC balance fields:
            #   'available' = funds free for new orders
            #   'held'      = funds locked in open orders
            #   'pending'   = unconfirmed deposits/withdrawals (NOT usable for trading)
            # Total trading balance = available + held (pending excluded intentionally)
            total_balance = Decimal(balance_entry["available"]) + Decimal(balance_entry["held"])
            remote_asset_names.add(asset_name)

            # NKC-4 (LOG-3): a REST snapshot requested BEFORE a local pre-adjust hold was applied
            # must not clobber that fresher hold — the stale snapshot otherwise lands ~1s after
            # order placement and briefly re-inflates available (co-deployed controllers over-place
            # in that window). Keep the local available; total is unaffected by order holds
            # (available+held is conserved by placement), so the REST total still applies.
            pre_adjust_ts = self._pre_adjusted_assets.get(asset_name)
            if pre_adjust_ts is not None and pre_adjust_ts >= poll_start_time:
                self.logger().debug(
                    f"Skipping REST available-balance overwrite for {asset_name}: local pre-adjust "
                    f"is newer than the REST snapshot request start "
                    f"({pre_adjust_ts - poll_start_time:+.3f}s).")
                self._account_balances[asset_name] = total_balance
                self._discard_newer_balance_generation(asset_name, poll_start_time)
                continue
            if request <= self._outdated_balance_requests.get(asset_name, 0):
                # Such an answer, too, but a message of the stream has replaced the local value since. The total of that
                # message is newer as well: it can have what has filled.
                self.logger().debug(
                    f"Skipping the REST balance of {asset_name}: it was asked for before the last order was confirmed.")
                continue

            available_balance = self._less_creation_holds(asset_name, Decimal(balance_entry["available"]), request)
            # REST vs WS reconciliation check (LOG 10)
            ws_available = self._account_available_balances.get(asset_name)
            if ws_available is not None and ws_available != available_balance:
                diff = available_balance - ws_available
                if abs(diff) > Decimal("0.00001") and total_balance > Decimal("0"):
                    reconciliation_diffs.append(
                        f"{asset_name}: WS={ws_available:.8f} REST={available_balance:.8f} "
                        f"delta={diff:+.8f}"
                    )

            self._account_available_balances[asset_name] = available_balance
            self._account_balances[asset_name] = total_balance
            self._discard_newer_balance_generation(asset_name, poll_start_time)
            applied.add(asset_name)
        self._end_creation_holds(request)

        # A successful HTTP response is not necessarily a complete account snapshot. NonKYC has
        # been observed returning hundreds of assets while omitting a non-zero USDT row for one
        # poll. Preserve omitted non-zero balances and fail closed until a later REST response
        # explicitly includes them. Zero-valued omitted rows may still be pruned normally.
        missing_asset_names = local_asset_names.difference(remote_asset_names)
        missing_nonzero_assets = {
            asset_name
            for asset_name in missing_asset_names
            if (
                self._account_balances.get(asset_name, Decimal("0")) != Decimal("0")
                or self._account_available_balances.get(asset_name, Decimal("0")) != Decimal("0")
            )
        }
        if missing_nonzero_assets:
            previous_missing = set(getattr(self, "_missing_nonzero_balance_assets", set()))
            self._balance_snapshot_incomplete = True
            self._missing_nonzero_balance_assets = set(missing_nonzero_assets)
            if not self._orders_reconciled_after_reconnect:
                # An earlier answer can have settled the balances. With that, nobody would ask for them again once the
                # orders are settled too, although new orders stay blocked. If only the subscription of the stream is
                # missing, process_subscription_snapshot does the same.
                self._balances_settled_after_reconnect = False
            if not self._balance_settling:
                self._balance_settling = True
                self._balance_settle_start = time.time()

            now = time.time()
            missing_changed = previous_missing != missing_nonzero_assets
            if missing_changed or now - self._last_incomplete_balance_warn >= 60.0:
                self._last_incomplete_balance_warn = now
                preserved = {
                    asset_name: {
                        "available": str(self._account_available_balances.get(asset_name, Decimal("0"))),
                        "total": str(self._account_balances.get(asset_name, Decimal("0"))),
                    }
                    for asset_name in sorted(missing_nonzero_assets)
                }
                self.logger().warning(
                    "Incomplete REST balance snapshot omitted previously non-zero asset(s) "
                    f"{sorted(missing_nonzero_assets)}; preserving cached values and pausing order creation "
                    "until REST confirms them."
                )
                self._emit_structured_event("balance_snapshot_incomplete", {
                    "missing_assets": sorted(missing_nonzero_assets),
                    "preserved_balances": preserved,
                })
        else:
            if getattr(self, "_balance_snapshot_incomplete", False):
                recovered_assets = sorted(getattr(self, "_missing_nonzero_balance_assets", set()))
                self.logger().info(
                    f"REST balance snapshot complete again; recovered omitted asset(s) {recovered_assets}."
                )
                self._emit_structured_event("balance_snapshot_complete", {
                    "recovered_assets": recovered_assets,
                })
            self._balance_snapshot_incomplete = False
            self._missing_nonzero_balance_assets.clear()
            if request > self._balance_requests_before_reconnect:
                self._balance_generations.update(dict.fromkeys(applied, poll_start_time))

        if reconciliation_diffs:
            self.logger().info(
                f"Balance reconciliation (REST overwrote WS): "
                + " | ".join(reconciliation_diffs)
            )
            self._emit_structured_event("balance_reconciled_ws_vs_rest", {
                "diffs": reconciliation_diffs,
                "count": len(reconciliation_diffs),
            })
            # Check for large balance mismatches — trigger second reconciliation pass
            BALANCE_RECONCILIATION_THRESHOLD = Decimal("1.0")
            large_diffs = []
            for d in reconciliation_diffs:
                try:
                    delta_str = d.split("delta=")[1].split(")")[0] if "delta=" in d else "0"
                    if abs(Decimal(delta_str)) > BALANCE_RECONCILIATION_THRESHOLD:
                        large_diffs.append(d)
                except Exception:
                    pass
            if large_diffs and not self._balance_recheck_in_progress:
                self.logger().warning(
                    f"Large balance mismatch detected ({len(large_diffs)} assets). "
                    f"Scheduling second reconciliation pass."
                )
                self._emit_structured_event("balance_large_mismatch_detected", {
                    "diffs": large_diffs,
                })
                self._balance_recheck_in_progress = True
                try:
                    await asyncio.sleep(2.0)
                    await self._update_balances()
                finally:
                    self._balance_recheck_in_progress = False
                return

        # An omitted non-zero asset is an incomplete-snapshot signal, not a zero balance. Trigger
        # one prompt confirmation pass while retaining the quarantine if the omission persists.
        if missing_nonzero_assets and not self._balance_recheck_in_progress:
            self.logger().warning(
                "Scheduling confirmation balance poll for incomplete REST snapshot."
            )
            self._balance_recheck_in_progress = True
            try:
                await asyncio.sleep(2.0)
                await self._update_balances()
            finally:
                self._balance_recheck_in_progress = False
            return

        if not missing_nonzero_assets:
            # An answer to a request from before the last reconnect does not know what was missed since. And if an order
            # was confirmed after the request, the balance of its asset was not taken from the answer, see above.
            if request > self._balance_requests_before_reconnect and all(
                    request > self._outdated_balance_requests.get(asset_name, 0) for asset_name in remote_asset_names):
                self._balances_settled_after_reconnect = True
            self._exit_balance_settling()

        asset_names_to_remove = missing_asset_names.difference(missing_nonzero_assets)
        for asset_name in asset_names_to_remove:
            self._account_available_balances.pop(asset_name, None)
            self._account_balances.pop(asset_name, None)
            self._balance_generations.pop(asset_name, None)

        # Periodic balance health snapshot (throttled to once per 60s)
        now = time.time()
        if now - self._last_balance_health_log > 60.0:
            self._last_balance_health_log = now
            non_zero = {
                asset: {
                    "avail": f"{self._account_available_balances.get(asset, Decimal('0')):.8f}",
                    "held": f"{(self._account_balances.get(asset, Decimal('0')) - self._account_available_balances.get(asset, Decimal('0'))):.8f}",
                    "total": f"{self._account_balances.get(asset, Decimal('0')):.8f}",
                }
                for asset in self._account_balances
                if self._account_balances[asset] > Decimal("0")
            }
            if non_zero:
                summary_parts = [f"{asset}: avail={v['avail']} held={v['held']} total={v['total']}"
                                 for asset, v in sorted(non_zero.items())]
                self.logger().info(
                    f"Balance health: {self.name} | balance_source={self.balance_data_source} | "
                    + " | ".join(summary_parts)
                )
            # Include WS reconnect stats (LOG 7)
            if self._ws_reconnect_count_since_log > 0:
                self.logger().info(
                    f"WS health: {self._ws_reconnect_count_since_log} reconnect(s) since last report, "
                    f"{self._ws_reconnect_count} total this session"
                )
                self._ws_reconnect_count_since_log = 0
            # API latency summary (LOG 9)
            if self._api_latency_samples:
                latency_parts = []
                for endpoint, samples in self._api_latency_samples.items():
                    if samples:
                        avg = sum(samples) / len(samples)
                        peak = max(samples)
                        latency_parts.append(f"{endpoint}: avg={avg:.0f}ms peak={peak:.0f}ms n={len(samples)}")
                if latency_parts:
                    self.logger().info(f"API latency: {' | '.join(latency_parts)}")
            # Error rate summary (LOG 13)
            self.logger().info(f"Error summary: {self._get_and_reset_error_summary()}")

    def _initialize_trading_pair_symbols_from_exchange_info(self, exchange_info: Dict[str, Any]):
        mapping = bidict()
        self.logger().debug(f"Initializing {len(exchange_info)} NonKYC trading pairs")

        for symbol_data in filter(nonkyc_utils.is_market_active, exchange_info):
            symbol = symbol_data["symbol"]
            base = symbol_data.get("primaryTicker")
            quote = symbol_data.get("secondaryTicker")

            if not base or not quote:
                # Fallback to splitting symbol
                parts = symbol.split('/')
                if len(parts) != 2:
                    self.logger().warning(f"Skipping market with unexpected symbol format: {symbol}")
                    continue
                base = base or parts[0]
                quote = quote or parts[1]

            # NKC-5: a base/quote containing a HB or exchange separator would corrupt the
            # derived trading pair (and any later split of it). 0 occurrences in the 347
            # live markets — cheap insurance against a future listing.
            if any(sep in str(base) or sep in str(quote) for sep in ("-", "_", "/")):
                self.logger().warning(
                    f"Skipping market {symbol}: base '{base}' or quote '{quote}' "
                    f"contains a separator character"
                )
                continue

            try:
                mapping[symbol] = combine_to_hb_trading_pair(base=base, quote=quote)
            except ValueDuplicationError:
                # NKC-5: a second market resolving to the same HB pair used to crash the
                # whole symbol-map build (connector dead). Keep the first mapping.
                self.logger().warning(
                    f"Duplicate trading pair for market {symbol} "
                    f"({combine_to_hb_trading_pair(base=base, quote=quote)}): "
                    f"keeping the first mapping"
                )
        self._set_trading_pair_symbol_map(mapping)

    # How long one bulk /tickers snapshot serves price lookups. Half the hummingbot-api
    # ticker-pool interval (30s): every pool cycle gets fresh data, and everything else
    # that asks in between shares the same snapshot instead of hitting the exchange.
    _TICKERS_SNAPSHOT_TTL_S = 15.0

    async def get_last_traded_prices(self, trading_pairs: List[str] = None) -> Dict[str, float]:
        """Bulk last-traded prices from ONE /tickers snapshot.

        The base implementation fans out one GET /ticker/{symbol} per pair. The
        hummingbot-api ticker pool requests EVERY listed pair (~400) every 30s, which
        turned that into a full 429 storm on 2026-07-13. Any multi-pair request is now
        served from a single cached /tickers call; a single-pair request keeps the
        fresher per-symbol endpoint (with the shared snapshot as its fallback)."""
        trading_pairs = trading_pairs or []
        if len(trading_pairs) <= 1:
            return await super().get_last_traded_prices(trading_pairs=trading_pairs)
        snapshot = await self._tickers_snapshot()
        result: Dict[str, float] = {}
        for trading_pair in trading_pairs:
            try:
                symbol = await self.exchange_symbol_associated_to_pair(trading_pair=trading_pair)
            except Exception:
                continue  # unknown/delisted pair: skip rather than fail the whole batch
            price = snapshot.get(symbol.replace("/", "_"))
            if price is not None:
                result[trading_pair] = price
        return result

    async def _tickers_snapshot(self) -> Dict[str, float]:
        """{ticker_id ("BASE_QUOTE"): last_price} from GET /tickers, cached for
        _TICKERS_SNAPSHOT_TTL_S. Single-flight: concurrent callers (ticker-pool warmup +
        collection loop + per-pair fallbacks) share one request instead of stampeding."""
        async with self._tickers_snapshot_lock:
            now = self._time()
            if (self._tickers_snapshot_cache is not None
                    and (now - self._tickers_snapshot_ts) < self._TICKERS_SNAPSHOT_TTL_S):
                return self._tickers_snapshot_cache
            all_tickers = await self._api_request(
                method=RESTMethod.GET,
                path_url=CONSTANTS.TICKER_BOOK_PATH_URL,
                limit_id=CONSTANTS.TICKER_BOOK_PATH_URL,
            )
            snapshot: Dict[str, float] = {}
            for ticker in all_tickers:
                ticker_id = ticker.get("ticker_id")
                last_price = ticker.get("last_price")
                if ticker_id is None or last_price is None:
                    continue
                try:
                    snapshot[ticker_id] = float(last_price)
                except (TypeError, ValueError):
                    continue
            self._tickers_snapshot_cache = snapshot
            self._tickers_snapshot_ts = now
            return snapshot

    async def _get_last_traded_price(self, trading_pair: str) -> float:
        symbol = await self.exchange_symbol_associated_to_pair(trading_pair=trading_pair)
        try:
            resp_json = await self._api_request(
                method=RESTMethod.GET,
                path_url=f"{CONSTANTS.TICKER_INFO_PATH_URL}/{symbol}",
                limit_id=CONSTANTS.TICKER_INFO_PATH_URL
            )
            return float(resp_json["last_price"])
        except Exception as primary_err:
            self.logger().debug(
                f"Primary ticker endpoint failed for {trading_pair} "
                f"(/{CONSTANTS.TICKER_INFO_PATH_URL}/{symbol}): {repr(primary_err)}. "
                f"Falling back to full tickers list."
            )
            try:
                # Shared short-TTL snapshot (single-flight): when MANY pairs fail over at
                # once (exchange blip), they share one /tickers call instead of N.
                snapshot = await self._tickers_snapshot()
                price = snapshot.get(symbol.replace("/", "_"))
                if price is None:
                    raise ValueError(f"Ticker not found for {trading_pair} in tickers list")
                return price
            except Exception as fallback_err:
                self.logger().warning(
                    f"Both ticker endpoints failed for {trading_pair}: "
                    f"primary={repr(primary_err)}, fallback={repr(fallback_err)}"
                )
                raise
