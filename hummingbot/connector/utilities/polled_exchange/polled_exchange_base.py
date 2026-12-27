import asyncio
import inspect
import math
import re
import time
import uuid
from abc import abstractmethod
from decimal import Decimal
from typing import Any, Dict, List, Optional, Set, Tuple

import aiohttp

from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.connector.constants import s_decimal_NaN
from hummingbot.connector.exchange_py_base import ExchangePyBase
from hummingbot.connector.utilities.polled_exchange import polled_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    OrderNotSentError,
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledRefusalError,
)
from hummingbot.connector.utilities.polled_exchange.polled_order_book_data_source import (
    PolledBook,
    PolledOrderBookTracker,
    PolledQuote,
    _is_positive,
)
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate
from hummingbot.core.utils.async_utils import safe_ensure_future

_NO_EXCHANGE_ORDER_ID = (None, "", CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID)

# Errors of a request that never left, because there was no connection to send it on.
_NOT_SENT_ERRORS = (
    aiohttp.ClientConnectorError,
    getattr(aiohttp, "ConnectionTimeoutError", aiohttp.ClientConnectorError),  # since aiohttp 3.10
)


class NoConnectionError(ConnectionError):
    """There was no connection to the exchange, so the request never left. Only the base class raises it."""


class PolledOrderTracker(ClientOrderTracker):
    """
    An order is open from the answer to its placing on, and only until something else is known of it. That answer can come
    after a status request has found fills of the order, or its end.
    """

    # Never by the text for an unknown exchange order id: more than one order can have it.

    def fetch_order(self, client_order_id: Optional[str] = None,
                    exchange_order_id: Optional[str] = None) -> Optional[InFlightOrder]:
        is_known = exchange_order_id not in _NO_EXCHANGE_ORDER_ID
        return super().fetch_order(client_order_id, exchange_order_id if is_known else None)

    def fetch_lost_order(self, client_order_id: Optional[str] = None,
                         exchange_order_id: Optional[str] = None) -> Optional[InFlightOrder]:
        is_known = exchange_order_id not in _NO_EXCHANGE_ORDER_ID
        return super().fetch_lost_order(client_order_id, exchange_order_id if is_known else None)

    def process_order_update(self, order_update: OrderUpdate):
        return safe_ensure_future(self._process_and_save(order_update))

    async def _process_and_save(self, order_update: OrderUpdate):
        """
        The recorder saves the orders when one was created, and when one that was created has filled or ends. It does so
        before the order is gone from here. So an order that ends before it was created is still in the saved state, and
        would come back after a restart. So would a failed one, as a lost order. That is why both are saved once more.

        An order that process_order_not_found has just declared lost does not come this way: it has to stay saved.
        """
        order = self.all_updatable_orders.get(order_update.client_order_id)
        was_created = order is not None and not order.is_pending_create
        await self._process_order_update(order_update)
        if (order is not None and order.client_order_id not in self.all_updatable_orders
                and (order.is_failure or not was_created)):
            self._connector._commit_tracking_states()

    async def _process_order_update(self, order_update: OrderUpdate):
        order = self.fetch_order(order_update.client_order_id, order_update.exchange_order_id)
        if order is not None:
            if (order.exchange_order_id in _NO_EXCHANGE_ORDER_ID
                    and order_update.exchange_order_id not in _NO_EXCHANGE_ORDER_ID):
                order.update_exchange_order_id(order_update.exchange_order_id)
            if order_update.new_state is OrderState.OPEN and not order.is_pending_create:
                return
        await super()._process_order_update(order_update)


class PolledExchangeBase(ExchangePyBase):
    """An exchange that is only asked, never listened to: no stream for the prices, and none for the account."""

    ORDER_POLL_INTERVAL = CONSTANTS.ORDER_POLL_INTERVAL
    QUOTE_POLL_INTERVAL = CONSTANTS.QUOTE_POLL_INTERVAL
    BALANCE_POLL_INTERVAL = CONSTANTS.BALANCE_POLL_INTERVAL
    # What an order holds is saved with the order itself, under this key.
    _HOLD_STATE_KEY = "polled_hold"
    # True: the order books have the best bid and the best ask only, with an amount that says nothing.
    ORDER_BOOK_IS_BEST_PRICES_ONLY = False
    # True: without keys there are no prices either.
    MARKET_DATA_NEEDS_KEYS = False
    # True: an order can be cancelled before its exchange order id is known.
    CAN_CANCEL_BY_CLIENT_ORDER_ID = False

    def __init__(self,
                 balance_asset_limit: Optional[Dict[str, Dict[str, Decimal]]] = None,
                 rate_limits_share_pct: Decimal = Decimal("100")):
        self._last_quotes: Dict[str, PolledQuote] = {}  # each price of a pair comes from the one quote it has here
        self._quote_requests = 0  # how many there were
        self._removed_at: Dict[str, int] = {}  # how many there were when this pair was removed
        self._has_read_balances = False
        self._is_account_refused = False
        self._has_read_rules = False
        self._pairs_being_added: Dict[str, asyncio.Task] = {}  # since the last start of the order book tracker
        self._placing_in_progress: Set[str] = set()  # the client order ids whose placing is not answered yet
        self._holds: Dict[str, Tuple[str, Decimal]] = {}  # by client order id: the token, and how much of it
        self._available_on_exchange: Dict[str, Decimal] = {}  # as the exchange said it last, without the holds
        self._balances_asked_at = -math.inf  # of time.monotonic()
        self._balance_requests = 0  # how many there were
        self._used_balance_request = 0  # the number of the one whose answer is in use
        self._are_balances_good = False  # whether the last request for them has worked
        self._has_order_read_failed = False  # in the status pass that runs, or in the last one
        self._is_settled = False  # whether the last status pass since the start was complete
        super().__init__(balance_asset_limit, rate_limits_share_pct)
        self._set_order_book_tracker(PolledOrderBookTracker(self._orderbook_ds, self.trading_pairs, self.domain))

    # === What each exchange fills in ===

    def _new_client_order_id(self) -> str:
        return uuid.uuid4().hex

    @abstractmethod
    async def _request_quotes(self, trading_pairs: List[str]) -> Dict[str, PolledBook]:
        """
        Asks the exchange for the prices of these pairs. A pair that the exchange does not know or gives no prices for is
        left out, so that the others keep theirs. So is one whose prices the exchange class itself finds too old.
        """
        raise NotImplementedError

    @abstractmethod
    async def _request_balances(self) -> Dict[str, Tuple[Decimal, Decimal]]:
        """
        Asks the exchange for the total and the available amount of each token. Raises PolledAuthError if the exchange
        refuses the signature, the key or the token: the connector is not ready then until the account can be read again.
        """
        raise NotImplementedError

    async def _send_order(self, order: InFlightOrder) -> str:
        """
        Sends the order once, reads the answer, and gives the exchange order id. Price and amount are rounded already.

        Any error counts as an unknown outcome, except for a refusal that _is_place_refusal recognizes. So whatever fails
        here before the request leaves has to raise OrderNotSentError.
        """
        raise OrderNotSentError("This connector does not place orders.")

    def _is_place_refusal(self, error: Exception) -> bool:
        """
        True only for an answer that is in the list of the exchange class, because it proves that there is no such order.
        It is asked about PolledRefusalError below HTTP 500 and about PolledAuthError.
        """
        return False

    # === Start and stop ===

    @property
    def status_dict(self) -> Dict[str, bool]:
        status = super().status_dict
        status["account_balance"] = status["account_balance"] and not self._is_account_refused
        # Also without trading: get_price rounds to the price step of the pair, and fails without the rules.
        status["trading_rule_initialized"] = len(self._trading_rules) > 0
        return status

    async def start_network(self):
        self._is_settled = False
        self._balances_asked_at = -math.inf  # the first pass after a start asks for them
        await super().start_network()
        if not self.is_trading_required:
            self._trading_rules_polling_task = safe_ensure_future(self._trading_rules_polling_loop())

    async def stop_network(self):
        for trading_pair, adding in self._pairs_being_added.items():
            if inspect.getcoroutinestate(adding.get_coro()) == inspect.CORO_SUSPENDED:  # it has begun, and is not done
                self._orderbook_ds.add_trading_pair(trading_pair)  # the next start makes its book
            adding.cancel()
        await super().stop_network()
        self._orderbook_ds.stop_and_empty_books()

    @property
    def _has_tracker_started(self) -> bool:
        """True from each start of the order book tracker to its stop. Paper trading starts the tracker only."""
        return self.order_book_tracker._init_order_books_task is not None

    async def add_trading_pair(self, trading_pair: str) -> bool:
        """
        False too if the network stops before the pair has its book. If its task had begun by then, stop_network puts the
        pair into the list, and the next start makes its book.

        Until the tracker has made its first books each caller waits on its own. So one who gives up leaves nothing behind.

        From then on whoever asks for a pair that is just being added waits for the same task and gets the same answer. So
        the task also goes on if one of those who wait for it is cancelled, or all of them. It ends by itself, as soon as
        the request for the price is over, and takes its entry with it. A stop of the tracker takes the entry away before:
        who asks after the next start gets a task of that start.
        """
        stops = self.order_book_tracker.stops
        while trading_pair not in self.order_books and not self.order_book_tracker.ready:
            await self._sleep(0.1)
            if trading_pair in self.order_books:
                return True  # another one who waited was faster, or the start has made the book
            if self.order_book_tracker.stops != stops:  # the next start can be at work already
                return False
        adding = self._pairs_being_added.get(trading_pair)
        if adding is None or adding.done():  # the entry goes a moment after the end, and the pair can be removed before
            # Not by the method of the base class: that would call the tracker in the first step of the task, and a stop can
            # come before.
            adding = asyncio.ensure_future(self.order_book_tracker.add_trading_pair(trading_pair))
            self._pairs_being_added[trading_pair] = adding
            adding.add_done_callback(lambda done: self._forget_addition(trading_pair, done))
        await asyncio.wait({adding})
        return not adding.cancelled() and adding.result()

    def _forget_addition(self, trading_pair: str, adding: asyncio.Task):
        """If the pair is being added once more already, that is the entry of the newer task."""
        if self._pairs_being_added.get(trading_pair) is adding:
            del self._pairs_being_added[trading_pair]

    async def remove_trading_pair(self, trading_pair: str) -> bool:
        """
        Nothing looks at the age of its price any more. So the book is emptied for those who still hold it.

        While the tracker makes the first books it goes through the list of the pairs, and would skip another pair if this
        one left the list. So it has to be done with them first, or be stopped. From then on nothing is awaited here, as a
        start in between would go through the list again. That is why the task of the pair, for whose end the tracker would
        wait, is taken from it.
        """
        while self._has_tracker_started and not self.order_book_tracker.ready:
            await self._sleep(0.1)
        order_book = self.order_books.get(trading_pair)
        tracking = self.order_book_tracker._tracking_tasks.pop(trading_pair, None)
        if tracking is not None:
            tracking.cancel()
        is_removed = await super().remove_trading_pair(trading_pair)
        if is_removed:
            self._removed_at[trading_pair] = self._quote_requests
            self._last_quotes.pop(trading_pair, None)
            self._orderbook_ds.empty_book(trading_pair, order_book)
        return is_removed

    async def _update_trading_rules(self):
        try:
            await super()._update_trading_rules()
            self._has_read_rules = True
        finally:
            # A pair can have lost its rule or got it back. Its price goes or comes in the same step.
            self._orderbook_ds.update_books()

    @property
    def _awaits_trading_rules(self) -> bool:
        """True from the start of the network until the trading rules could be read once."""
        return self._trading_rules_polling_task is not None and not self._has_read_rules

    def _lacks_trading_rule(self, trading_pair: str) -> bool:
        """
        True if the pair has no trading rule, or none yet. Its order book is empty then: get_price rounds each price to the
        price step of the pair, and fails without the rule.

        False as long as nobody asks for the rules. Paper trading starts the order book tracker and nothing else of the
        connector, and it rounds by steps of its own.
        """
        return (self._has_read_rules or self._awaits_trading_rules) and trading_pair not in self._trading_rules

    # === No stream, no time of the exchange ===

    @property
    def client_order_id_prefix(self) -> str:
        return ""

    def _create_user_stream_tracker(self):
        return None

    def _create_user_stream_tracker_task(self):
        return None

    def _create_user_stream_data_source(self):
        return None

    async def _user_stream_event_listener(self):
        await asyncio.Event().wait()

    def _is_user_stream_initialized(self) -> bool:
        """There is no stream to wait for. The first answer about the balances shows that the account can be read."""
        return self._has_read_balances or not self.is_trading_required

    def _get_poll_interval(self, timestamp: float) -> float:
        return self.ORDER_POLL_INTERVAL

    async def _update_time_synchronizer(self, pass_on_non_cancelled_error: bool = False):
        pass

    def _is_request_exception_related_to_time_synchronizer(self, request_exception: Exception) -> bool:
        # True would send the request a second time, also one that places an order.
        return False

    # === Orders placing ===

    def buy(self,
            trading_pair: str,
            amount: Decimal,
            order_type: OrderType = OrderType.LIMIT,
            price: Decimal = s_decimal_NaN,
            **kwargs) -> str:
        return self._start_order(TradeType.BUY, trading_pair, amount, order_type, price, **kwargs)

    def sell(self,
             trading_pair: str,
             amount: Decimal,
             order_type: OrderType = OrderType.LIMIT,
             price: Decimal = s_decimal_NaN,
             **kwargs) -> str:
        return self._start_order(TradeType.SELL, trading_pair, amount, order_type, price, **kwargs)

    def _start_order(self, trade_type: TradeType, trading_pair: str, amount: Decimal, order_type: OrderType,
                     price: Decimal, **kwargs) -> str:
        order_id = self._new_client_order_id()
        safe_ensure_future(self._create_order(
            trade_type=trade_type,
            order_id=order_id,
            trading_pair=trading_pair,
            amount=amount,
            order_type=order_type,
            price=price,
            **kwargs))
        return order_id

    async def _create_order(self,
                            trade_type: TradeType,
                            order_id: str,
                            trading_pair: str,
                            amount: Decimal,
                            order_type: OrderType,
                            price: Optional[Decimal] = None,
                            **kwargs):
        """
        Refuses first what can be refused here. Without a trading rule the base class fails before it tracks the order, and
        without a usable price in the middle: nobody would hear that the order has ended.
        """
        try:
            self._price_and_amount_to_send(trading_pair, order_type, price, amount)
        except Exception as error:
            refusal = error if isinstance(error, OrderNotSentError) else OrderNotSentError(
                f"Price and amount cannot be rounded to the steps of {trading_pair} ({type(error).__name__}).")
            # An amount that is no number, or is below zero, would keep the tracker from reporting the failure.
            amount = amount if _is_positive(amount) else Decimal(0)
            price = s_decimal_NaN if price is None else price
            self.start_tracking_order(
                order_id=order_id, exchange_order_id=None, trading_pair=trading_pair, trade_type=trade_type, price=price,
                amount=amount, order_type=order_type, **kwargs)
            self._on_order_failure(
                order_id=order_id, trading_pair=trading_pair, amount=amount, trade_type=trade_type,
                order_type=order_type, price=price, exception=refusal, **kwargs)
            return
        await super()._create_order(
            trade_type=trade_type, order_id=order_id, trading_pair=trading_pair, amount=amount, order_type=order_type,
            price=price, **kwargs)

    def _price_and_amount_to_send(self, trading_pair: str, order_type: OrderType, price: Decimal,
                                  amount: Decimal) -> Tuple[Decimal, Decimal]:
        """
        Both rounded down to the steps of the exchange. Raises OrderNotSentError if such an order may not be sent.

        The position executor knows by some of these texts that another try is of no use.
        """
        if order_type not in self.supported_order_types():
            raise OrderNotSentError(f"{order_type} is not in the list of supported order types.")
        if self._is_account_refused:
            raise OrderNotSentError("The exchange refuses the key or the signature, so no new order is accepted.")
        quote = self._last_good_quote(trading_pair)
        if quote is None or quote.is_old:
            raise OrderNotSentError(
                f"There is no good price of {trading_pair} from the last {CONSTANTS.PRICE_MAX_AGE} seconds.")
        rule = self._trading_rules.get(trading_pair)
        if rule is None:
            raise OrderNotSentError(f"There is no trading rule for {trading_pair}.")
        if not _is_positive(price) or not _is_positive(amount):
            raise OrderNotSentError("Price and amount have to be numbers above zero.")
        price = self.quantize_order_price(trading_pair, price)
        amount = self.quantize_order_amount(trading_pair, amount)
        if price <= 0:
            raise OrderNotSentError(f"The price is lower than the price step {rule.min_price_increment}.")
        if amount <= 0 or amount < rule.min_order_size:
            raise OrderNotSentError(f"The amount {amount} is lower than minimum order size {rule.min_order_size}.")
        if amount > rule.max_order_size:
            raise OrderNotSentError(f"The amount {amount} is higher than maximum order size {rule.max_order_size}.")
        min_value = max(rule.min_notional_size, rule.min_order_value)
        if price * amount < min_value:
            raise OrderNotSentError(f"The value {price * amount} is lower than minimum notional size {min_value}.")
        return price, amount

    async def _place_order(self,
                           order_id: str,
                           trading_pair: str,
                           amount: Decimal,
                           trade_type: TradeType,
                           order_type: OrderType,
                           price: Decimal,
                           **kwargs) -> Tuple[str, float]:
        """
        Saves the order and sends it once. Raises only if the exchange does not have the order for certain. If nobody can
        say so, the exchange order id is UNKNOWN: the order counts as open, and is looked up by its client order id.

        Up to the request nothing is awaited. So the hold is there before anybody else reads the balance.
        """
        if (price, amount) != self._price_and_amount_to_send(trading_pair, order_type, price, amount):
            raise OrderNotSentError(f"Price and amount are not rounded to the steps of {trading_pair}.")
        order = self._order_tracker.fetch_tracked_order(order_id)
        if order is None:
            raise OrderNotSentError("The order is not tracked, so it cannot be saved.")
        self._holds[order_id] = self._new_hold(order)
        self._show_available_balances()
        if not self._commit_tracking_states():
            raise OrderNotSentError("The order could not be saved, so it was not sent.")
        self._placing_in_progress.add(order_id)
        try:
            # The time includes the wait for the rate limit and the reading of the answer.
            exchange_order_id = await asyncio.wait_for(self._send_order(order), timeout=CONSTANTS.PLACE_ORDER_TIMEOUT)
            if not isinstance(exchange_order_id, str) or exchange_order_id in _NO_EXCHANGE_ORDER_ID:
                raise PolledAnswerIncompleteError("The answer does not say the exchange order id.")
        except (Exception, asyncio.CancelledError) as error:
            # Also if this task is cancelled: the request can have left. Nothing is awaited any more after this, so the
            # task ends all the same.
            if not self._is_creation_outcome_unknown(error):
                raise
            has_safe_text = isinstance(error, (PolledRefusalError, PolledAuthError, PolledAnswerIncompleteError))
            self.logger().warning(
                f"Nobody can say whether the exchange has order {order_id} "
                f"({error if has_safe_text else type(error).__name__}). It is kept, and not sent again.")
            exchange_order_id = CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID
        finally:
            self._placing_in_progress.discard(order_id)
        return exchange_order_id, self._time()

    def _is_creation_outcome_unknown(self, error: BaseException) -> bool:
        """
        False only if the request never left, or if the answer is a refusal from the list of the exchange. HTTP 5xx is
        never one, whatever the list says: the exchange can have carried out the request before it failed.
        """
        if isinstance(error, (OrderNotSentError, NoConnectionError)):
            return False
        is_answer = isinstance(error, PolledAuthError) or (isinstance(error, PolledRefusalError) and error.status < 500)
        return not (is_answer and self._is_place_refusal(error))

    @staticmethod
    def _amount_step(exchange_step: Decimal) -> Optional[Decimal]:
        """
        The amount step for the trading rule of a pair. None: the pair gets no rule.

        The order tracker compares amounts with eight decimals. So a finer step of the exchange is replaced by that one, if
        each amount in it is one in the step of the exchange too.
        """
        if not _is_positive(exchange_step):
            return None
        if exchange_step >= CONSTANTS.MIN_AMOUNT_STEP:
            return exchange_step
        return CONSTANTS.MIN_AMOUNT_STEP if CONSTANTS.MIN_AMOUNT_STEP % exchange_step == 0 else None

    # === What is saved ===

    def _create_order_tracker(self) -> ClientOrderTracker:
        return PolledOrderTracker(connector=self)

    def _commit_tracking_states(self) -> bool:
        """True only if the recorder of this connector has written the orders and their holds, and the write is committed."""
        from hummingbot.connector.markets_recorder import MarketsRecorder  # it imports the connectors

        recorder = MarketsRecorder._shared_instance
        if recorder is None or self not in recorder._markets:
            return False
        try:
            with recorder.sql_manager.get_new_session() as session:
                with session.begin():
                    recorder.save_market_states(recorder.config_file_path, self, session=session)
        except Exception as error:
            # Not its text: that of a database has the statement with everything that was to be written.
            self.logger().warning(
                f"The orders could not be saved ({type(error).__name__}). A restart would find them as they were saved last.")
            return False
        return True

    @property
    def tracking_states(self) -> Dict[str, Any]:
        states = super().tracking_states
        for order_id, (token, amount) in self._holds.items():
            if order_id in states:
                states[order_id][self._HOLD_STATE_KEY] = [token, str(amount)]
        return states

    def restore_tracking_states(self, saved_states: Dict[str, Any]):
        """
        Only an order of unknown outcome gets its hold back. Every balance that is asked for from now on has what the others
        hold.
        """
        super().restore_tracking_states(saved_states)
        for order_id, order in self._order_tracker.all_updatable_orders.items():
            if order_id not in saved_states or self._is_outcome_known(order_id):
                continue
            try:
                token, amount = saved_states[order_id][self._HOLD_STATE_KEY]
                self._holds[order_id] = token, Decimal(amount)
            except (ArithmeticError, KeyError, TypeError, ValueError):
                if order.price.is_finite():  # an order without a price was refused here, and never sent
                    self._holds[order_id] = self._new_hold(order)
        self._show_available_balances()

    # === Holds ===

    def _new_hold(self, order: InFlightOrder) -> Tuple[str, Decimal]:
        """What the exchange can take or reserve for the whole order at most."""
        if order.trade_type is TradeType.SELL:
            return order.base_asset, order.amount
        fee = self.get_fee(
            order.base_asset, order.quote_asset, order.order_type, order.trade_type, order.amount, order.price,
            is_maker=False)
        return order.quote_asset, order.price * order.amount * (1 + fee.percent)

    def _is_outcome_known(self, order_id: str) -> bool:
        """
        The exchange has named the order, or the order has ended. A balance that is asked for from then on knows it. An
        order that counts as lost has not ended yet.
        """
        if order_id in self._placing_in_progress:
            return False
        order = self._order_tracker.all_updatable_orders.get(order_id)
        return order is None or order.exchange_order_id not in _NO_EXCHANGE_ORDER_ID

    def _show_available_balances(self):
        """To be called after each change of the holds and of what the exchange says."""
        available_balances = dict(self._available_on_exchange)
        for token, amount in self._holds.values():
            if token in available_balances:
                available_balances[token] -= amount
        self._account_available_balances = {
            token: max(Decimal(0), available) for token, available in available_balances.items()}

    @property
    def is_balance_settling(self) -> bool:
        """
        True from the start until the first complete status pass, and while a pass has failed. The balances and the orders
        need not fit together then, so a controller places no new orders.
        """
        return not self._is_settled

    async def _status_polling_loop_fetch_updates(self):
        self._has_order_read_failed = False
        is_complete = False
        try:
            await super()._status_polling_loop_fetch_updates()  # it only logs most errors
            is_complete = self._are_balances_good and not self._has_order_read_failed
        finally:
            self._is_settled = is_complete

    async def _handle_update_error_for_active_order(self, order: InFlightOrder, error: Exception):
        self._has_order_read_failed = True
        await super()._handle_update_error_for_active_order(order, error)

    # === Prices ===

    def _last_good_quote(self, trading_pair: str) -> Optional[PolledQuote]:
        """
        It can be too old: see PolledQuote.is_old. None for a pair that was removed, until it is in the list again. A pair
        that was never in the list has a price for those who ask.
        """
        is_removed = trading_pair in self._removed_at and trading_pair not in self.trading_pairs
        return None if is_removed else self._last_quotes.get(trading_pair)

    async def _update_quotes(self, trading_pairs: List[str]):
        """
        Asks once. The last good quote of a pair stays, with its age, if the answer comes too late, is not good or may not
        replace it. The answer to a request from before the removal of a pair never counts for it.
        """
        self._quote_requests += 1
        request, asked_at = self._quote_requests, time.monotonic()
        books = await asyncio.wait_for(self._request_quotes(trading_pairs), timeout=CONSTANTS.QUOTE_REQUEST_TIMEOUT)
        for trading_pair in trading_pairs:
            book = books.get(trading_pair)
            if book is None or not book.is_good or request <= self._removed_at.get(trading_pair, 0):
                continue
            quote = PolledQuote(book, asked_at, request)
            if quote.may_replace(self._last_quotes.get(trading_pair)):
                self._last_quotes[trading_pair] = quote

    async def _get_last_traded_price(self, trading_pair: str) -> float:
        quote = self._last_good_quote(trading_pair)
        if quote is None or quote.is_old:
            await self._update_quotes([trading_pair])
            self._orderbook_ds.update_books()  # the book must not go on showing the quote that was too old
        quote = self._orderbook_ds.quote_to_show(trading_pair)
        if quote is None:
            raise PolledAnswerIncompleteError(f"There is no good price for {trading_pair}.")
        return float(quote.book.price)

    # === Requests ===

    async def _update_balances(self):
        """
        Asks at most once per BALANCE_POLL_INTERVAL, and in between only if a hold waits for its end. The answer ends the
        holds of the orders whose outcome was known when it was asked for. No other answer does: it can be from before the
        exchange had the order.

        Also raises if the last request has failed and the next one is not due yet. Otherwise it would look as if the
        balances were good again.
        """
        ending = [order_id for order_id in self._holds if self._is_outcome_known(order_id)]
        asked_at = time.monotonic()
        if not ending and asked_at - self._balances_asked_at < self.BALANCE_POLL_INTERVAL:
            if not self._are_balances_good:
                raise PolledAnswerIncompleteError(
                    "The last request for the balances has failed, and the next one is not due yet.")
            return
        self._balances_asked_at = asked_at
        self._balance_requests += 1
        request = self._balance_requests
        try:
            balances = await self._read_balances()
        except Exception:
            self._are_balances_good = False
            raise
        if request < self._used_balance_request:
            return  # a later request was answered first, and has ended holds that this answer knows nothing of
        self._used_balance_request = request
        for order_id in ending:
            self._holds.pop(order_id, None)
        self._account_balances = {token: total for token, (total, _) in balances.items()}
        self._available_on_exchange = {token: available for token, (_, available) in balances.items()}
        self._show_available_balances()
        self._has_read_balances = True
        self._are_balances_good = True
        self._is_account_refused = False

    async def _read_balances(self) -> Dict[str, Tuple[Decimal, Decimal]]:
        try:
            # The loop that asks for the orders waits for this too. So it has to be over before the next poll is due.
            balances = await asyncio.wait_for(self._request_balances(), timeout=self.ORDER_POLL_INTERVAL / 2)
        except PolledAuthError:
            self._is_account_refused = True
            raise
        except asyncio.TimeoutError as error:
            raise self._without_details(error) from None
        if not all(isinstance(amount, Decimal) and amount.is_finite() for row in balances.values() for amount in row):
            raise PolledAnswerIncompleteError("An amount in the answer about the balances is not a number.")
        return balances

    async def _api_request(self, path_url: str, *args, **kwargs) -> Dict[str, Any]:
        """
        The web layer puts the URL with its query and the body of the answer into its errors, and the loops of the base
        class log them. So each of them is replaced here by one that says what happened without these.
        """
        try:
            return await super()._api_request(path_url, *args, **kwargs)
        except (IOError, aiohttp.ClientError, ValueError) as error:
            raise self._without_details(error) from None

    @staticmethod
    def _without_details(error: Exception) -> Exception:
        if isinstance(error, _NOT_SENT_ERRORS):  # first of all, because one of them is a timeout too
            return NoConnectionError(f"There is no connection to the exchange ({type(error).__name__}).")
        if isinstance(error, asyncio.TimeoutError):
            return asyncio.TimeoutError("The exchange did not answer in time.")
        status = re.search(r"HTTP status is (\d+)", str(error))
        if status is not None:
            return PolledRefusalError(int(status[1]), "", "The exchange answered with an error.")
        if isinstance(error, (aiohttp.ContentTypeError, ValueError)):
            return PolledAnswerIncompleteError("The answer of the exchange cannot be read.")
        return ConnectionError(f"The connection to the exchange failed ({type(error).__name__}).")
