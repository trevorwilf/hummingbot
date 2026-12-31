import asyncio
import json
import logging
import math
import os.path
import platform
import sqlite3
import sys
import threading
import time
import uuid
from dataclasses import replace
from decimal import Decimal
from functools import partial
from shutil import move
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Set, Tuple, Union

import pandas as pd
from pydantic import ValidationError
from sqlalchemy import func, or_
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from sqlalchemy.orm import Query, Session

from hummingbot import data_path
from hummingbot.client.config.client_config_map import MarketDataCollectionConfigMap
from hummingbot.connector.connector_base import ConnectorBase
from hummingbot.connector.utils import TradeFillOrderDetails
from hummingbot.core.data_type.common import OrderType, PriceType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, TradeUpdate
from hummingbot.core.data_type.trade_fee import TradeFeeBase
from hummingbot.core.event.event_forwarder import SourceInfoEventForwarder
from hummingbot.core.event.events import (
    BuyOrderCompletedEvent,
    BuyOrderCreatedEvent,
    FundingPaymentCompletedEvent,
    MarketEvent,
    MarketOrderFailureEvent,
    OrderCancelledEvent,
    OrderExpiredEvent,
    OrderFilledEvent,
    PositionAction,
    RangePositionLiquidityAddedEvent,
    RangePositionLiquidityRemovedEvent,
    SellOrderCompletedEvent,
    SellOrderCreatedEvent,
)
from hummingbot.core.rate_oracle.rate_oracle import RateOracle
from hummingbot.logger import HummingbotLogger
from hummingbot.logger.structured_event_logger import get_structured_logger
from hummingbot.model.controllers import Controllers
from hummingbot.model.executors import Executors
from hummingbot.model.funding_payment import FundingPayment
from hummingbot.model.market_data import MarketData
from hummingbot.model.market_state import MarketState
from hummingbot.model.order import Order
from hummingbot.model.order_status import OrderStatus
from hummingbot.model.position import Position
from hummingbot.model.range_position_update import RangePositionUpdate
from hummingbot.model.bot_run import BotRun
from hummingbot.model.sql_connection_manager import SQLConnectionManager
from hummingbot.model.trade_fill import TradeFill
from hummingbot.persistence.lifecycle_event import LifecycleEvent
from hummingbot.persistence.lifecycle_writer import LifecycleWriter
from hummingbot.strategy_v2.controllers.controller_base import ControllerConfigBase
from hummingbot.strategy_v2.models.executors_info import ExecutorInfo


class _FeeRateSource:
    """
    The rate oracle, except that a rate of zero counts as no rate. TradeFeeBase leaves a flat fee out of the total when
    its rate is zero, and the recorder must not store a total that a charge is missing from.
    """

    def get_pair_rate(self, trading_pair: str) -> Optional[Decimal]:
        return RateOracle.get_instance().get_pair_rate(trading_pair) or None

    def __str__(self) -> str:
        return str(RateOracle.get_instance())


class OrderOrigin(NamedTuple):
    """Whose an order is by the database, and what a controller needs to tell how much of it is in its books."""
    controller_id: Optional[str]
    executor_id: Optional[str]
    # The trades that the other orders of this executor had in the run that has placed them, each with its amount in base
    # and in quote, and with its fee, or None if that cannot be read. The columns cut an amount and a price to six
    # decimals. The fee has all of them.
    other_fills: Tuple[Tuple[Decimal, Decimal, Optional[TradeFeeBase]], ...]
    # The trades of this order that were recorded in a later run than that
    later_trade_ids: Set[str]
    # An executor is stored when it is archived, and when the bot stops. One whose run was killed is not.
    is_executor_stored: bool
    # When the first run after that of the order began, in seconds. None if this run is the first one after it, and 0 if
    # the database does not say which run has placed the order.
    next_run_started: Optional[float]


class _FillToWrite(NamedTuple):
    event: OrderFilledEvent
    fee_in_quote: Optional[Decimal]
    exchange_order_id: Optional[str]
    tracked_order: Optional[InFlightOrder]
    received_timestamp_ms: int


class MarketsRecorder:
    _logger = None
    _RETRY_INTERVAL = 60.0
    _shared_instance: "MarketsRecorder" = None
    market_event_tag_map: Dict[int, MarketEvent] = {
        event_obj.value: event_obj
        for event_obj in MarketEvent.__members__.values()
    }
    _LIFECYCLE_EVENT_MAP: Dict[MarketEvent, str] = {
        MarketEvent.OrderCancelled: "cancel_confirmed",
        MarketEvent.OrderFailure: "failed",
        MarketEvent.BuyOrderCompleted: "completed",
        MarketEvent.SellOrderCompleted: "completed",
        MarketEvent.OrderExpired: "expired",
    }
    # What a connector gives as the exchange order id of an order when the answer to its creation did not say it. It names
    # no order, and more than one can have it. A row of an older build can contain it.
    _UNKNOWN_EXCHANGE_ORDER_ID = "UNKNOWN"
    _MAX_BIGINT = 2 ** 63 - 1
    # The largest trade_fee_in_quote each table can hold: TradeFill stores a 64-bit count of millionths,
    # RangePositionUpdate stores a float.
    _MAX_FILL_FEE_IN_QUOTE = Decimal(_MAX_BIGINT) / 10 ** 6
    _MAX_RANGE_FEE_IN_QUOTE = Decimal(sys.float_info.max)

    @classmethod
    def logger(cls) -> HummingbotLogger:
        if cls._logger is None:
            cls._logger = logging.getLogger(__name__)
        return cls._logger

    @classmethod
    def get_instance(cls, *args, **kwargs) -> "MarketsRecorder":
        if cls._shared_instance is None:
            cls._shared_instance = MarketsRecorder(*args, **kwargs)
        return cls._shared_instance

    def __init__(self,
                 sql: SQLConnectionManager,
                 markets: List[ConnectorBase],
                 config_file_path: str,
                 strategy_name: str,
                 market_data_collection: MarketDataCollectionConfigMap,
                 bot_run_id: Optional[str] = None):
        if threading.current_thread() != threading.main_thread():
            raise EnvironmentError("MarketsRecorded can only be initialized from the main thread.")

        self._ev_loop: asyncio.AbstractEventLoop = asyncio.get_event_loop()
        self._sql_manager: SQLConnectionManager = sql
        self._markets: List[ConnectorBase] = markets
        self._config_file_path: str = config_file_path
        self._strategy_name: str = strategy_name
        self._market_data_collection_config: MarketDataCollectionConfigMap = market_data_collection
        self._market_data_collection_task: Optional[asyncio.Task] = None
        self._bot_run_id: Optional[str] = bot_run_id
        self._lifecycle_writer: Optional[LifecycleWriter] = None
        # What could not be written about an order, by what it is: the event, and the call that writes it
        self._missed_records: Dict[str, Tuple[Any, Callable[[], None]]] = {}
        self._retry_handle: Optional[asyncio.TimerHandle] = None
        # A later cumulative fill includes the earlier ones. They must reach the database together.
        self._pending_fills: Dict[Tuple[str, str], Dict[str, _FillToWrite]] = {}
        # The script config of the bot that this one goes on from, or None. See restore_market_states.
        resumed_from = os.environ.get("RESUMED_FROM_SCRIPT_CONFIG")
        self._resumed_from: Optional[str] = resumed_from if resumed_from not in ("", config_file_path) else None
        # Internal collection of trade fills in connector will be used for remote/local history reconciliation
        for market in self._markets:
            trade_fills = self._trades_to_hand_back(market)
            market.add_trade_fills_from_market_recorder({TradeFillOrderDetails(tf.market,
                                                                               tf.exchange_trade_id,
                                                                               tf.symbol) for tf in trade_fills})

            market.add_exchange_order_ids_from_market_recorder(self._exchange_order_ids_that_can_fill(market))

        self._create_order_forwarder: SourceInfoEventForwarder = SourceInfoEventForwarder(self._did_create_order)
        self._fill_order_forwarder: SourceInfoEventForwarder = SourceInfoEventForwarder(self._did_fill_order)
        self._cancel_order_forwarder: SourceInfoEventForwarder = SourceInfoEventForwarder(self._did_cancel_order)
        self._fail_order_forwarder: SourceInfoEventForwarder = SourceInfoEventForwarder(self._did_fail_order)
        self._complete_order_forwarder: SourceInfoEventForwarder = SourceInfoEventForwarder(self._did_complete_order)
        self._expire_order_forwarder: SourceInfoEventForwarder = SourceInfoEventForwarder(self._did_expire_order)
        self._funding_payment_forwarder: SourceInfoEventForwarder = SourceInfoEventForwarder(self._did_complete_funding_payment)
        self._update_range_position_forwarder: SourceInfoEventForwarder = SourceInfoEventForwarder(self._did_update_range_position)

        self._event_pairs: List[Tuple[MarketEvent, SourceInfoEventForwarder]] = [
            (MarketEvent.BuyOrderCreated, self._create_order_forwarder),
            (MarketEvent.SellOrderCreated, self._create_order_forwarder),
            (MarketEvent.OrderFilled, self._fill_order_forwarder),
            (MarketEvent.OrderCancelled, self._cancel_order_forwarder),
            (MarketEvent.OrderFailure, self._fail_order_forwarder),
            (MarketEvent.BuyOrderCompleted, self._complete_order_forwarder),
            (MarketEvent.SellOrderCompleted, self._complete_order_forwarder),
            (MarketEvent.OrderExpired, self._expire_order_forwarder),
            (MarketEvent.FundingPaymentCompleted, self._funding_payment_forwarder),
            (MarketEvent.RangePositionLiquidityAdded, self._update_range_position_forwarder),
            (MarketEvent.RangePositionLiquidityRemoved, self._update_range_position_forwarder),
        ]
        MarketsRecorder._shared_instance = self

    @staticmethod
    def _get_quote_context(market, trading_pair) -> dict:
        """Grab BBO from order book for lifecycle event context."""
        best_bid = best_ask = mid_price = spread_bps = None
        try:
            ob = market.get_order_book(trading_pair)
            if ob:
                _bid = ob.get_price(False)
                _ask = ob.get_price(True)
                if _bid:
                    best_bid = str(_bid)
                if _ask:
                    best_ask = str(_ask)
                if _bid and _ask:
                    mid = (float(_bid) + float(_ask)) / 2
                    if mid > 0:
                        spread_bps = str(round((float(_ask) - float(_bid)) / mid * 10000, 2))
                        mid_price = str(mid)
        except Exception:
            pass
        return {"best_bid": best_bid, "best_ask": best_ask, "mid_price": mid_price, "spread_bps": spread_bps}

    def _start_market_data_recording(self):
        self._market_data_collection_task = self._ev_loop.create_task(self._record_market_data())

    async def _record_market_data(self):
        failed_pairs = set()
        while True:
            try:
                if all(ex.ready for ex in self._markets):
                    with self._sql_manager.get_new_session() as session:
                        with session.begin():
                            for market in self._markets:
                                exchange = market.display_name
                                for trading_pair in market.trading_pairs:
                                    pair = (exchange, trading_pair)
                                    try:
                                        mid_price = market.get_price_by_type(trading_pair, PriceType.MidPrice)
                                        best_bid = market.get_price_by_type(trading_pair, PriceType.BestBid)
                                        best_ask = market.get_price_by_type(trading_pair, PriceType.BestAsk)
                                        # A missing price can also be NaN. It would fail only at commit, for every pair.
                                        if not all(Decimal(p).is_finite() for p in (mid_price, best_bid, best_ask)):
                                            raise ValueError("Missing market price.")
                                        order_book = market.get_order_book(trading_pair)
                                        depth = self._market_data_collection_config.market_data_collection_depth + 1
                                        market_data = MarketData(
                                            timestamp=self.db_timestamp,
                                            exchange=exchange,
                                            trading_pair=trading_pair,
                                            mid_price=mid_price,
                                            best_bid=best_bid,
                                            best_ask=best_ask,
                                            order_book={
                                                "bid": list(order_book.bid_entries())[:depth],
                                                "ask": list(order_book.ask_entries())[:depth]}
                                        )
                                        session.add(market_data)
                                    except Exception as error:
                                        if pair not in failed_pairs:
                                            self.logger().error(
                                                f"Could not record market data for {exchange} {trading_pair} "
                                                f"({type(error).__name__}).")
                                            failed_pairs.add(pair)
                                    else:
                                        failed_pairs.discard(pair)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self.logger().error(f"Unexpected error while recording market data ({type(error).__name__}).")
            finally:
                await self._sleep(self._market_data_collection_config.market_data_collection_interval)

    @property
    def sql_manager(self) -> SQLConnectionManager:
        return self._sql_manager

    @property
    def config_file_path(self) -> str:
        return self._config_file_path

    @property
    def strategy_name(self) -> str:
        return self._strategy_name

    @property
    def db_timestamp(self) -> int:
        return int(time.time() * 1e3)

    def start(self):
        for market in self._markets:
            for event_pair in self._event_pairs:
                market.add_listener(event_pair[0], event_pair[1])
        if self._market_data_collection_config.market_data_collection_enabled:
            self._start_market_data_recording()
        # Create BotRun row and set bot_run_id on structured logger
        if self._bot_run_id:
            try:
                connector_names = [m.display_name for m in self._markets]
                trading_pairs = []
                for m in self._markets:
                    trading_pairs.extend(m.trading_pairs)
                db_backend = self._sql_manager.engine.dialect.name
                with self._sql_manager.get_new_session() as session:
                    with session.begin():
                        bot_run = BotRun(
                            id=self._bot_run_id,
                            started_ts_ms=int(time.time() * 1e3),
                            strategy_name=self._strategy_name,
                            config_file_path=self._config_file_path,
                            connectors=connector_names,
                            trading_pairs=trading_pairs,
                            db_backend=db_backend,
                            host_name=platform.node(),
                        )
                        session.add(bot_run)
                get_structured_logger().set_bot_run_id(self._bot_run_id)
                get_structured_logger().emit("bot_run_started",
                    bot_run_id=self._bot_run_id,
                    strategy_name=self._strategy_name,
                    connectors=connector_names,
                    trading_pairs=trading_pairs)
            except Exception as e:
                self.logger().warning(f"Failed to create BotRun row: {e}")
            # Create lifecycle writer
            try:
                self._lifecycle_writer = LifecycleWriter(
                    sql_manager=self._sql_manager,
                    bot_run_id=self._bot_run_id,
                    log_dir="logs",
                    structured_logger=get_structured_logger(),
                )
            except Exception as e:
                self.logger().warning(f"Failed to create LifecycleWriter: {e}")

    def add_market(self, market: ConnectorBase):
        """Add a new market/connector dynamically."""
        if market not in self._markets:
            self._markets.append(market)

            # Add trade fills from recorder
            trade_fills = self._trades_to_hand_back(market)
            market.add_trade_fills_from_market_recorder({TradeFillOrderDetails(tf.market,
                                                                               tf.exchange_trade_id,
                                                                               tf.symbol) for tf in trade_fills
                                                         if tf.market == market.name})

            # Add exchange order IDs
            market.add_exchange_order_ids_from_market_recorder(self._exchange_order_ids_that_can_fill(market))

            # Add event listeners
            for event_pair in self._event_pairs:
                market.add_listener(event_pair[0], event_pair[1])

    def remove_market(self, market: ConnectorBase):
        """Remove a market/connector dynamically."""
        if market in self._markets:
            # Remove event listeners
            for event_pair in self._event_pairs:
                market.remove_listener(event_pair[0], event_pair[1])

            # Remove from markets list
            self._markets.remove(market)

    def write_end_of_run(self, stop_reason: str = "operator_stop"):
        """
        Update BotRun row with end time and stop reason. The run has ended when the bot has stopped, also if the recorder
        stays for what a connector still reports.
        """
        if self._bot_run_id:
            try:
                with self._sql_manager.get_new_session() as session:
                    with session.begin():
                        bot_run = session.query(BotRun).filter(BotRun.id == self._bot_run_id).one_or_none()
                        if bot_run is not None:
                            bot_run.ended_ts_ms = int(time.time() * 1e3)
                            bot_run.stop_reason = stop_reason
            except Exception as e:
                # Without an end, the row says that the run goes on. So the recorder has not stopped, and the caller has to
                # stop it again.
                self.logger().warning(f"Failed to update BotRun row on stop: {e}")
                raise

    def stop(self, stop_reason: str = "operator_stop"):
        for market in self._markets:
            for event_pair in self._event_pairs:
                market.remove_listener(event_pair[0], event_pair[1])
        if self._market_data_collection_task is not None:
            self._market_data_collection_task.cancel()
        self.write_end_of_run(stop_reason)
        if self._retry_handle is not None:
            self._retry_handle.cancel()
            self._retry_handle = None
        if self._bot_run_id:
            get_structured_logger().emit("bot_run_stopped",
                bot_run_id=self._bot_run_id,
                stop_reason=stop_reason)
        # Close lifecycle writer
        if self._lifecycle_writer:
            try:
                self._lifecycle_writer.close()
            except Exception:
                pass

    def store_or_update_executor(self, executor):
        with self._sql_manager.get_new_session() as session:
            existing_executor = session.query(Executors).filter(Executors.id == executor.config.id).one_or_none()
            serialized_config = executor.executor_info.model_dump_json()
            executor_dict = json.loads(serialized_config)
            if existing_executor:
                # Update existing executor
                for attr, value in executor_dict.items():
                    setattr(existing_executor, attr, value)
            else:
                # Insert new executor
                new_executor = Executors(**executor_dict)
                session.add(new_executor)
            session.commit()

    def store_position(self, position: Position):
        with self._sql_manager.get_new_session() as session:
            session.add(position)
            session.commit()

    def update_or_store_position(self, position: Position) -> str:
        """Returns the id of the row, which can be another one than the position came with."""
        with self._sql_manager.get_new_session() as session:
            # A position that was loaded from a row comes back with the id of that row, on whichever side it is now
            existing_position = session.query(Position).filter(Position.id == position.id).first()
            if existing_position is None:
                # Check if a position already exists for this controller, connector, trading pair, and side
                existing_position = session.query(Position).filter(
                    Position.controller_id == position.controller_id,
                    Position.connector_name == position.connector_name,
                    Position.trading_pair == position.trading_pair,
                    Position.side == position.side
                ).first()

            if existing_position:
                # Update the existing position
                existing_position.side = position.side
                existing_position.timestamp = position.timestamp
                existing_position.volume_traded_quote = position.volume_traded_quote
                existing_position.amount = position.amount
                existing_position.breakeven_price = position.breakeven_price
                existing_position.unrealized_pnl_quote = position.unrealized_pnl_quote
                # realized_pnl_quote must be updated too: it holds the position's cumulative gross
                # realized PnL. Omitting it froze the stored value at first-insert, so realized PnL
                # accrued after the first session was never persisted and was lost on restart.
                existing_position.realized_pnl_quote = position.realized_pnl_quote
                existing_position.cum_fees_quote = position.cum_fees_quote
            else:
                # Insert new position
                session.add(position)

            row_id = (existing_position or position).id  # the commit would make it read the row again
            session.commit()
            return row_id

    def store_controller_config(self, controller_config: ControllerConfigBase):
        with self._sql_manager.get_new_session() as session:
            config = json.loads(controller_config.json())
            base_columns = ["id", "timestamp", "type"]
            controller = Controllers(id=config["id"],
                                     timestamp=time.time(),
                                     type=config["controller_type"],
                                     config={k: v for k, v in config.items() if k not in base_columns})
            session.add(controller)
            session.commit()

    def get_executors_by_ids(self, executor_ids: List[str]):
        with self._sql_manager.get_new_session() as session:
            executors = session.query(Executors).filter(Executors.id.in_(executor_ids)).all()
            return executors

    def get_executors_by_controller(self, controller_id: str = None) -> List[ExecutorInfo]:
        with self._sql_manager.get_new_session() as session:
            executors = session.query(Executors).filter(Executors.controller_id == controller_id).all()
            return self._to_executor_infos(executors)

    def get_all_executors(self) -> List[ExecutorInfo]:
        with self._sql_manager.get_new_session() as session:
            executors = session.query(Executors).all()
            return self._to_executor_infos(executors)

    @classmethod
    def _to_executor_infos(cls, executors: List[Executors]) -> List[ExecutorInfo]:
        """
        Returns the executors that can be read. A configuration can break a rule that the build that stored it did not
        have. Such a record is set aside with a log line: it must not cost the other records, or the start of the bot.
        """
        executor_infos = []
        for executor in executors:
            try:
                executor_infos.append(executor.to_executor_info())
            except Exception as e:
                if isinstance(e, ValidationError):
                    reason = "; ".join(f"{'.'.join(map(str, error['loc']))}: {error['msg']}" for error in e.errors())
                else:
                    reason = repr(e)
                cls.logger().error(
                    f"The stored executor {executor.id} cannot be read and is set aside: {reason}. It stays in the "
                    f"database, but the reports leave it out: type {executor.type}, controller "
                    f"{executor.controller_id}, close type {executor.close_type}, profit {executor.net_pnl_quote}, "
                    f"fees {executor.cum_fees_quote}, volume {executor.filled_amount_quote}.")
        return executor_infos

    def get_positions_by_ids(self, position_ids: List[str]) -> List[Position]:
        with self._sql_manager.get_new_session() as session:
            positions = session.query(Position).filter(Position.id.in_(position_ids)).all()
            return positions

    def get_positions_by_controller(self, controller_id: str = None) -> List[Position]:
        with self._sql_manager.get_new_session() as session:
            positions = session.query(Position).filter(Position.controller_id == controller_id).all()
            return positions

    def get_all_positions(self) -> List[Position]:
        with self._sql_manager.get_new_session() as session:
            positions = session.query(Position).all()
            return positions

    def get_orders_for_config_and_market(self, config_file_path: str, market: ConnectorBase,
                                         with_exchange_order_id_present: Optional[bool] = False,
                                         number_of_rows: Optional[int] = None) -> List[Order]:
        with self._sql_manager.get_new_session() as session:
            filters = [Order.config_file_path == config_file_path,
                       Order.market == market.display_name]
            if with_exchange_order_id_present:
                filters.append(Order.exchange_order_id != self._UNKNOWN_EXCHANGE_ORDER_ID)  # nor is it NULL then
            query: Query = (session
                            .query(Order)
                            .filter(*filters)
                            .order_by(Order.creation_timestamp))
            if number_of_rows is None:
                return query.all()
            else:
                return query.limit(number_of_rows).all()

    def _exchange_order_ids_that_can_fill(self, market: ConnectorBase, number_of_rows: int = 2000) -> Dict[str, str]:
        """
        Returns the client order ID of each exchange order ID that a fill can still arrive for. A connector records a
        fill that it has missed only if it knows the order. These are the orders that changed last, because an old order
        can have been cancelled a moment ago, and the orders that have not ended, however long ago they changed. A bot
        that goes on from another one also gets the orders of that one, and those that it has taken over.
        """
        ended = [event.name for event in self._LIFECYCLE_EVENT_MAP]
        order_ids: Dict[str, str] = {}
        with self._sql_manager.get_new_session() as session:
            is_ours = Order.config_file_path == self._config_file_path
            if self._resumed_from is not None:
                is_ours = or_(is_ours, Order.config_file_path == self._resumed_from,
                              Order.id.in_(self._saved_order_ids(market, session)))
            changed_last: Query = (session
                                   .query(Order.exchange_order_id, Order.id)
                                   .filter(is_ours,
                                           Order.market == market.display_name,
                                           Order.exchange_order_id.isnot(None),
                                           Order.exchange_order_id != self._UNKNOWN_EXCHANGE_ORDER_ID)
                                   .order_by(Order.last_update_timestamp.desc()))
            for query in (changed_last, changed_last.filter(Order.last_status.notin_(ended))):
                for exchange_order_id, order_id in query.limit(number_of_rows).all():
                    order_ids.setdefault(exchange_order_id, order_id)
        return order_ids

    def get_recorded_end(self, order_id: str) -> Optional[str]:
        """
        Returns the event that has ended an order, or None if none is recorded. A failure does not count: a connector
        also gives up an order as failed that the exchange did not find for a while, and that one can still be open.
        """
        ends = {event.name for event in self._LIFECYCLE_EVENT_MAP} - {MarketEvent.OrderFailure.name}
        with self._sql_manager.get_new_session() as session:
            last_status = session.query(Order.last_status).filter(Order.id == order_id).scalar()
        return last_status if last_status in ends else None

    def get_origin_of_order(self, order: InFlightOrder) -> Optional[OrderOrigin]:
        """
        Returns where an order comes from that a connector has taken over, or None if it has no row. A run can be killed
        before the exchange has answered the creation of an order. That one gets its row when the exchange names it, with
        the origin that the order itself has, so until then it is taken from there.
        """
        order_id = order.client_order_id
        with self._sql_manager.get_new_session() as session:
            record = session.get(Order, order_id)
            if record is None and not order.is_pending_create:
                return None
            source = order if record is None else record
            controller_id, executor_id = source.controller_id, source.executor_id
            if controller_id is None or executor_id is None:
                return OrderOrigin(controller_id, executor_id, (), set(), False, 0.0)
            # The run that has placed it. The row has the one that has recorded the creation, and that can be a later one.
            run_id = order.bot_run_id or source.bot_run_id
            other_fills, later_trade_ids = [], set()
            trades = session.query(
                TradeFill.order_id, TradeFill.exchange_trade_id, TradeFill.amount, TradeFill.price,
                TradeFill.trade_fee, TradeFill.bot_run_id
            ).join(Order, TradeFill.order_id == Order.id).filter(Order.executor_id == executor_id)
            for trade_order_id, trade_id, amount, price, fee, bot_run_id in trades:
                # A trade without a run counts as one of the run that has placed the order
                is_later = bot_run_id is not None and bot_run_id != run_id
                if trade_order_id != order_id and not is_later:
                    other_fills.append((amount, amount * price, self._read_fee(fee)))
                elif trade_order_id == order_id and is_later:
                    later_trade_ids.add(trade_id)
            executor = session.query(Executors.id).filter(Executors.id == executor_id).first()
            run = session.get(BotRun, run_id) if run_id is not None else None
            next_run_started = 0.0
            if run is not None:
                known_runs = {run.id, self._bot_run_id} - {None}  # a NULL in the list would exclude every row
                started_ts_ms = session.query(func.min(BotRun.started_ts_ms)).filter(
                    BotRun.id.notin_(known_runs), BotRun.started_ts_ms >= run.started_ts_ms).scalar()
                next_run_started = None if started_ts_ms is None else started_ts_ms / 1e3
            return OrderOrigin(controller_id, executor_id, tuple(other_fills), later_trade_ids,
                               executor is not None, next_run_started)

    @staticmethod
    def _read_fee(fee: Any) -> Optional[TradeFeeBase]:
        """The fee in the row of a trade, or None if it cannot be read. The other trades can be used all the same."""
        try:
            return TradeFeeBase.from_json(fee)
        except Exception:
            return None

    def get_recorded_fees(self, order_id: str) -> Dict[str, Optional[Decimal]]:
        """Returns the fee in quote of each trade of an order, by trade ID, as it was converted when the trade was
        reported. None if it was not available then."""
        with self._sql_manager.get_new_session() as session:
            trades = session.query(TradeFill.exchange_trade_id, TradeFill.trade_fee_in_quote).filter(
                TradeFill.order_id == order_id)
            return {trade_id: fee for trade_id, fee in trades}

    def get_recorded_order(self, order_id: str) -> Optional[InFlightOrder]:
        """
        Returns an order with its trades from the database, for one that the connector does not know any more, or None if
        it is not recorded. Its state is not set. The columns cut a price and an amount to six decimals.
        """
        with self._sql_manager.get_new_session() as session:
            record = session.get(Order, order_id)
            if record is None:
                return None
            fills = session.query(TradeFill).filter(
                TradeFill.order_id == order_id).order_by(TradeFill.timestamp).all()
            trade_type = record.trade_type or next((fill.trade_type for fill in fills), None)
            if trade_type is None:  # the row of an older build, and nothing has filled
                return None
            order = InFlightOrder(
                client_order_id=order_id, exchange_order_id=record.exchange_order_id, trading_pair=record.symbol,
                order_type=OrderType[record.order_type], trade_type=TradeType[trade_type], amount=record.amount,
                price=record.price, creation_timestamp=record.creation_timestamp / 1e3)
            order.controller_id = record.controller_id
            order.executor_id = record.executor_id
            order.level_id = record.level_id
            for fill in fills:
                order.update_with_trade_update(TradeUpdate(
                    trade_id=fill.exchange_trade_id, client_order_id=order_id, exchange_order_id=fill.exchange_order_id,
                    trading_pair=fill.symbol, fill_timestamp=(fill.exchange_timestamp_ms or fill.timestamp) / 1e3,
                    fill_price=fill.price, fill_base_amount=fill.amount, fill_quote_amount=fill.price * fill.amount,
                    fee=TradeFeeBase.from_json(fill.trade_fee)))
            return order

    def _trades_to_hand_back(self, market: ConnectorBase) -> List[TradeFill]:
        """Returns the trades that a connector must not report again: the newest ones of the bot, and if it goes on from
        another one, the newest ones of that one and all of the orders that it has taken over."""
        trades = self.get_trades_for_config(self._config_file_path, 2000)
        if self._resumed_from is not None:
            trades += self.get_trades_for_config(self._resumed_from, 2000)
            with self._sql_manager.get_new_session() as session:
                trades += (session
                           .query(TradeFill)
                           .filter(TradeFill.market == market.display_name,
                                   TradeFill.order_id.in_(self._saved_order_ids(market, session)))
                           .all())
        return trades

    def get_trades_of_controller(self, controller_id: str, since: float) -> List[TradeFill]:
        """Recorded trades from since (seconds), inclusive at the recorder's millisecond precision."""
        # The tracker's event timestamp can be the preceding clock tick. Prefer the fill's own time,
        # then its local receipt time, falling back to the event for rows without either.
        trade_time = func.coalesce(TradeFill.exchange_timestamp_ms, TradeFill.received_timestamp_ms, TradeFill.timestamp)
        with self._sql_manager.get_new_session() as session:
            return (session.query(TradeFill)
                    .filter(TradeFill.controller_id == controller_id, trade_time >= int(since * 1000))
                    .order_by(trade_time, TradeFill.order_id, TradeFill.exchange_trade_id)
                    .all())

    def get_trades_for_config(self, config_file_path: str, number_of_rows: Optional[int] = None) -> List[TradeFill]:
        with self._sql_manager.get_new_session() as session:
            query: Query = (session
                            .query(TradeFill)
                            .filter(TradeFill.config_file_path == config_file_path)
                            .order_by(TradeFill.timestamp.desc()))
            if number_of_rows is None:
                return query.all()
            else:
                return query.limit(number_of_rows).all()

    def save_market_states(self, config_file_path: str, market: ConnectorBase, session: Session,
                           filled_order_id: Optional[str] = None):
        market_states: Optional[MarketState] = self.get_market_states(config_file_path, market, session=session)
        timestamp: int = self.db_timestamp
        saved_state = self._strict_json(market.tracking_states)
        self._set_saved_fee_totals(saved_state)

        # The tracker has already applied a fill by the time it tells us. Until its transaction succeeds,
        # keep the entire previous order (including holds and fingerprint), even if it has since ended.
        # Other orders must still be saved, in particular before sending a new one.
        pending = {order_id for name, order_id in self._pending_fills
                   if name == market.display_name and order_id != filled_order_id}
        if pending:
            previous = market_states.saved_state if market_states is not None else {}
            # Lists alongside the orders hold processed trade IDs and the fill poll watermark.
            lists = [key for key, value in saved_state.items() if isinstance(value, list)]
            for key in lists:
                if key in previous:
                    saved_state[key] = previous[key]
                else:
                    del saved_state[key]
            for order_id in pending:
                if order_id in previous:
                    saved_state[order_id] = previous[order_id]
                elif not getattr(market, "SAVES_ORDERS_WITH_FINGERPRINT", False):
                    # An order that is put together here has no fingerprint, and would count as damaged after a restart.
                    fills = self._pending_fills[market.display_name, order_id]
                    self._save_before_first_fill(saved_state, order_id, fills)

        if market_states is not None:
            market_states.saved_state = saved_state
            market_states.timestamp = timestamp
        else:
            market_states = MarketState(config_file_path=config_file_path,
                                        market=market.display_name,
                                        timestamp=timestamp,
                                        saved_state=saved_state)
            session.add(market_states)

    @classmethod
    def _save_before_first_fill(cls, saved_state: Dict[str, Any], order_id: str, pending: Dict[str, _FillToWrite]):
        """A stream can beat creation, or even the first checkpoint can fail. Keep the order replayable."""
        order = saved_state.get(order_id)
        if order is None:
            # The tracker may have removed the order since the first failed write.
            tracked = next(iter(pending.values())).tracked_order
            if not isinstance(tracked, InFlightOrder):
                return  # a history event without a tracked order
            order = saved_state[order_id] = cls._strict_json(tracked.to_json())
        if not isinstance(order, dict) or not order.get("order_fills"):
            return
        fills = order["order_fills"]
        for trade_id in pending:
            fill = fills.pop(trade_id, None)
            if fill is None:
                continue
            order.get("fill_sources", {}).pop(trade_id, None)
            for asset in ("base", "quote"):
                key = f"executed_amount_{asset}"
                order[key] = str(Decimal(order[key]) - Decimal(fill[f"fill_{asset}_amount"]))
        if order["last_state"] not in (str(OrderState.PENDING_CREATE.value), str(OrderState.PENDING_CANCEL.value)):
            order["last_state"] = str(OrderState.PARTIALLY_FILLED.value if fills else OrderState.OPEN.value)
        for key, to_quote in (("cumulative_fee_paid_base", False), ("cumulative_fee_paid_quote", True)):
            order[key] = cls._saved_fee_total(order, to_quote)

    @classmethod
    def _strict_json(cls, value: Any) -> Any:
        """
        Returns the value with None in place of every NaN or infinite float. JSON has no such numbers and PostgreSQL
        refuses them. The states are saved in the same transaction as a fill, so the fill would be lost with them.
        """
        if isinstance(value, float):
            return value if math.isfinite(value) else None
        if isinstance(value, dict):
            return {key: cls._strict_json(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [cls._strict_json(item) for item in value]
        return value

    @classmethod
    def _set_saved_fee_totals(cls, saved_state: Dict[str, Any]):
        """
        Writes the fee totals of the saved orders by the rule of the fill's own record: None when a fee cannot be
        converted. An order itself answers zero, or the part it could convert, because the executors add that number up.
        """
        for order_state in saved_state.values():
            # A connector can save other data next to its orders, and an order of a gateway has no totals.
            if not isinstance(order_state, dict) or not order_state.get("order_fills"):
                continue
            for key, to_quote in (("cumulative_fee_paid_base", False), ("cumulative_fee_paid_quote", True)):
                if key in order_state:
                    order_state[key] = cls._saved_fee_total(order_state, to_quote)

    @classmethod
    def _saved_fee_total(cls, order_state: Dict[str, Any], to_quote: bool) -> Optional[float]:
        try:
            total = float(sum(cls._convert_fee(trade_fee=TradeFeeBase.from_json(fill["fee"]),
                                               trading_pair=order_state["trading_pair"],
                                               price=Decimal(fill["fill_price"]),
                                               amount=Decimal(fill["fill_base_amount"]),
                                               to_quote=to_quote)
                              for fill in order_state["order_fills"].values()))
            return total if math.isfinite(total) else None
        except Exception:
            # The order has logged the error, and the fill in the same transaction must not be lost.
            return None

    def restore_market_states(self, config_file_path: str, market: ConnectorBase):
        """
        Gives a connector the orders back that were saved for it. If nothing is saved under the name of this bot, and
        RESUMED_FROM_SCRIPT_CONFIG names the bot that it goes on from, the connector takes over the orders of that one.
        """
        with self._sql_manager.get_new_session() as session:
            market_states: Optional[MarketState] = self.get_market_states(config_file_path, market, session=session)
            if market_states is None and self._resumed_from is not None:
                market_states = self._take_over_market_states(config_file_path, market, session)

            if market_states is not None:
                market.restore_tracking_states(market_states.saved_state)

    def _take_over_market_states(
            self, config_file_path: str, market: ConnectorBase, session: Session) -> Optional[MarketState]:
        """Saves what the bot before has saved under the name of this one too, so that a restart finds it there. The row
        of the bot before stays as it is."""
        earlier_states = self.get_market_states(self._resumed_from, market, session=session)
        if earlier_states is None:
            self.logger().warning(
                f"This bot goes on from {self._resumed_from}, but nothing is saved under that name for "
                f"{market.display_name}. If that bot has left orders open there, this one does not know them.")
            return None
        market_states = MarketState(config_file_path=config_file_path,
                                    market=market.display_name,
                                    timestamp=self.db_timestamp,
                                    saved_state=earlier_states.saved_state)
        session.add(market_states)
        session.commit()
        self.logger().info(f"The orders that {self._resumed_from} has saved for {market.display_name} are taken over.")
        return market_states

    def _saved_order_ids(self, market: ConnectorBase, session: Session) -> List[str]:
        """The orders that are saved for a connector, or that it will take over. An order keeps the name of the bot that
        has placed it, and the bot before can have taken it over itself."""
        market_states = (self.get_market_states(self._config_file_path, market, session=session)
                         or self.get_market_states(self._resumed_from, market, session=session))
        return list(market_states.saved_state or {}) if market_states is not None else []

    def get_market_states(self,
                          config_file_path: str,
                          market: ConnectorBase,
                          session: Session) -> Optional[MarketState]:
        query: Query = (session
                        .query(MarketState)
                        .filter(MarketState.config_file_path == config_file_path,
                                MarketState.market == market.display_name))
        market_states: Optional[MarketState] = query.one_or_none()
        return market_states

    @classmethod
    def _known_exchange_order_id(cls, exchange_order_id: Any) -> Optional[str]:
        """Returns the ID, or None if it does not say which order it is."""
        is_known = (isinstance(exchange_order_id, str)
                    and exchange_order_id not in ("", cls._UNKNOWN_EXCHANGE_ORDER_ID))
        return exchange_order_id if is_known else None

    def _fill_in_exchange_order_id(self, market: ConnectorBase, order_record: Order, exchange_order_id: Optional[str]):
        """Completes the row of an order whose exchange order ID was not known yet. A known one is never replaced."""
        if exchange_order_id and self._known_exchange_order_id(order_record.exchange_order_id) is None:
            order_record.exchange_order_id = exchange_order_id
            market.add_exchange_order_ids_from_market_recorder({exchange_order_id: order_record.id})

    @classmethod
    def _exchange_order_id_for_event(cls, market: ConnectorBase, evt) -> Optional[str]:
        """Resolve identity from this event or its exact client order, never by pair."""
        exchange_order_id = cls._known_exchange_order_id(getattr(evt, "exchange_order_id", None))
        if exchange_order_id is not None:
            return exchange_order_id
        try:
            tracker = market._order_tracker
            tracked = tracker.all_orders.get(evt.order_id)
            if tracked is None:
                tracked = tracker._lost_orders.get(evt.order_id)
            return cls._known_exchange_order_id(tracked.exchange_order_id if tracked is not None else None)
        except AttributeError:
            return None

    @staticmethod
    def _convert_fee(trade_fee: TradeFeeBase,
                     trading_pair: str,
                     price: Decimal,
                     amount: Decimal,
                     to_quote: bool) -> Decimal:
        """Returns the fee expressed in the quote or the base asset. Raises when a charge cannot be converted."""
        # A charge of zero is known without a rate, so a missing rate for it must not hide the other charges.
        flat_fees = [flat_fee for flat_fee in trade_fee.flat_fees if flat_fee.amount != 0]
        if trade_fee.percent == 0 and not flat_fees:
            return Decimal("0")
        if len(flat_fees) < len(trade_fee.flat_fees):
            trade_fee = replace(trade_fee, flat_fees=flat_fees)
        base_asset, quote_asset = trading_pair.split("-")
        return trade_fee.fee_amount_in_token(
            trading_pair=trading_pair,
            price=price,
            order_amount=amount,
            token=quote_asset if to_quote else base_asset,
            rate_source=_FeeRateSource(),
        )

    def _fee_in_quote(self,
                      trade_fee: TradeFeeBase,
                      trading_pair: str,
                      price: Decimal,
                      amount: Decimal,
                      max_fee: Decimal) -> Optional[Decimal]:
        """
        Returns the fee expressed in the quote asset, or None when it cannot be converted. None is stored as
        "unavailable" and is not the same as zero, which means that no fee was charged. A conversion that fails
        never raises here, so it cannot stop the record from being written.

        :param max_fee: the largest value the column can hold. A larger fee is unavailable too.
        """
        try:
            fee_in_quote = self._convert_fee(trade_fee, trading_pair, price, amount, to_quote=True)
            if fee_in_quote.is_finite() and abs(fee_in_quote) <= max_fee:
                return fee_in_quote
            reason = f"the result is {fee_in_quote}"
        except Exception as e:
            reason = e
        self.logger().error(f"Error calculating fee in quote for {trading_pair}: {reason}. "
                            f"It will be stored in the DB as unavailable.")
        return None

    @classmethod
    def _seconds_to_ms(cls, timestamp: Optional[float]) -> Optional[int]:
        """Returns None for a time that is missing, cannot be read or does not fit in its column."""
        try:
            timestamp_ms = int(float(timestamp) * 1e3)
        except (TypeError, ValueError, OverflowError):
            return None
        return timestamp_ms if 0 < timestamp_ms <= cls._MAX_BIGINT else None

    @staticmethod
    def _tracked_order(market: ConnectorBase, order_id: str) -> Optional[InFlightOrder]:
        try:
            tracker = market._order_tracker
            order = tracker.all_orders.get(order_id)
            return order if order is not None else tracker._lost_orders.get(order_id)
        except Exception:  # not every market has an order tracker
            return None

    @staticmethod
    def _creation_of(market: ConnectorBase, order_id: str) -> str:
        return f"creation of order {order_id} on {market.display_name}"

    def _write_or_keep(self, record: str, evt: Any, write: Callable[[], None]):
        """
        The order tracker reports an event of an order only once: it goes on, and the sender of an event only logs the
        error of a listener. So what cannot be written is kept for ``write_missed_records``. A connector can still report
        it again: NonKYC looks for trades that are not in the database in its history. What was kept from the first
        report counts then, because the rate has changed since, and the tracker can have forgotten the order.

        :param record: what is written, for the log and the error. It names the market, because two can use the same ID.
        :param write: writes it. It can be called much later, so it has everything that belongs to the moment of the
            event: the times, the fee at the rate of that moment, and the order, which the tracker forgets.
        """
        evt, write = self._missed_records.get(record, (evt, write))
        try:
            write()
        except Exception:
            self._missed_records[record] = (evt, write)
            if self._retry_handle is None:
                self._retry_handle = self._ev_loop.call_later(self._RETRY_INTERVAL, self._retry_missed_records)
            raise
        self._missed_records.pop(record, None)

    def _retry_missed_records(self):
        self._retry_handle = None
        if self._missed_records:
            try:
                self.write_missed_records(periodic=True)
            except RuntimeError:
                # Each failure has already been logged. Keep trying even on an otherwise idle market. The time counts from
                # here, so that a write that hangs leaves the bot its time.
                self._retry_handle = self._ev_loop.call_later(self._RETRY_INTERVAL, self._retry_missed_records)

    @staticmethod
    def _database_unavailable(error: Exception) -> bool:
        if isinstance(error, DBAPIError) and error.connection_invalidated:
            return True
        if not isinstance(error, OperationalError):
            return False
        # A SQLite OperationalError can also be specific to one table. Strip the extended
        # result code so e.g. SQLITE_BUSY_SNAPSHOT counts as SQLITE_BUSY.
        code = getattr(error.orig, "sqlite_errorcode", None)
        return code is None or (code & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_CANTOPEN)

    def write_missed_records(self, *, periodic: bool = False):
        """
        Try again, in the same order, to write what could not be written. Raises an error if a part still cannot be. As long
        as something was written, what is left is tried once more: the end of an order waits for its fills.

        :param periodic: this is a try while the bot runs, and another one follows
        """
        failed, is_written = {}, True
        while self._missed_records and is_written:
            failed, is_written = {}, False
            for record, (evt, write) in list(self._missed_records.items()):
                try:
                    write()
                except Exception as error:
                    failed[record] = (evt, error)
                    # A lock or an unavailable database costs a synchronous wait on the event loop.
                    # Pay it once per round. The final retry at shutdown still tries every record.
                    if periodic and self._database_unavailable(error):
                        is_written = False
                        break
                else:
                    self._missed_records.pop(record, None)
                    is_written = True
        for record, (evt, error) in failed.items():
            # The last try says what is lost with the process.
            self.logger().error(f"The {record} still cannot be written ({type(error).__name__})" + (
                "." if periodic else f": {evt}"))
        if not periodic:
            for (market, order_id), fills in self._pending_fills.items():
                self.logger().error(f"Not in the database for order {order_id} on {market}: trades {', '.join(fills)}.")
        if self._missed_records:
            raise RuntimeError(f"This is not in the database: {', '.join(self._missed_records)}")

    def _did_create_order(self,
                          event_tag: int,
                          market: ConnectorBase,
                          evt: Union[BuyOrderCreatedEvent, SellOrderCreatedEvent]):
        if threading.current_thread() != threading.main_thread():
            self._ev_loop.call_soon_threadsafe(self._did_create_order, event_tag, market, evt)
            return

        self._write_or_keep(self._creation_of(market, evt.order_id), evt, partial(
            self._write_created_order, event_tag, market, evt, self._exchange_order_id_for_event(market, evt),
            self._tracked_order(market, evt.order_id), self.db_timestamp))

    def _write_created_order(self,
                             event_tag: int,
                             market: ConnectorBase,
                             evt: Union[BuyOrderCreatedEvent, SellOrderCreatedEvent],
                             exchange_order_id: Optional[str],
                             tracked: Optional[InFlightOrder],
                             received_timestamp_ms: int):
        base_asset, quote_asset = evt.trading_pair.split("-")
        timestamp = int(evt.creation_timestamp * 1e3)
        event_type: MarketEvent = self.market_event_tag_map[event_tag]
        trade_type_str = "BUY" if event_type == MarketEvent.BuyOrderCreated else "SELL"

        event_data = {}
        with self._sql_manager.get_new_session() as session:
            with session.begin():
                recorded_order: Optional[Order] = session.get(Order, evt.order_id)
                if recorded_order is not None:
                    self._fill_in_exchange_order_id(market, recorded_order, exchange_order_id)
                    # It can never be written a second time, so it must not be kept for another try
                    self.logger().warning(f"The {self._creation_of(market, evt.order_id)} is already recorded.")
                    return
                order_record: Order = Order(id=evt.order_id,
                                            config_file_path=self._config_file_path,
                                            strategy=self._strategy_name,
                                            market=market.display_name,
                                            symbol=evt.trading_pair,
                                            base_asset=base_asset,
                                            quote_asset=quote_asset,
                                            creation_timestamp=timestamp,
                                            order_type=evt.type.name,
                                            amount=Decimal(evt.amount),
                                            leverage=evt.leverage if evt.leverage else 1,
                                            price=Decimal(evt.price) if evt.price == evt.price else Decimal(0),
                                            position=evt.position if evt.position else PositionAction.NIL.value,
                                            last_status=event_type.name,
                                            last_update_timestamp=timestamp,
                                            exchange_order_id=exchange_order_id,
                                            trade_type=trade_type_str,
                                            bot_run_id=self._bot_run_id)
                order_status: OrderStatus = OrderStatus(order=order_record,
                                                        timestamp=timestamp,
                                                        status=event_type.name,
                                                        exchange_order_id=exchange_order_id,
                                                        received_timestamp_ms=received_timestamp_ms,
                                                        bot_run_id=self._bot_run_id)
                # Propagate controller/executor/level IDs from in-flight order
                try:
                    if tracked:
                        order_record.controller_id = getattr(tracked, 'controller_id', None)
                        order_record.executor_id = getattr(tracked, 'executor_id', None)
                        order_record.level_id = getattr(tracked, 'level_id', None)
                        order_status.level_id = getattr(tracked, 'level_id', None)
                except Exception:
                    pass

                session.add(order_record)
                session.add(order_status)
                if exchange_order_id:
                    market.add_exchange_order_ids_from_market_recorder({exchange_order_id: evt.order_id})
                self.save_market_states(self._config_file_path, market, session=session)

                event_data = {
                    "order_id": evt.order_id,
                    "exchange_order_id": exchange_order_id,
                    "trading_pair": evt.trading_pair,
                    "order_type": evt.type.name,
                    "trade_type": trade_type_str,
                    "price": str(evt.price),
                    "amount": str(evt.amount),
                    "connector": market.display_name,
                    "controller_id": order_record.controller_id,
                    "executor_id": order_record.executor_id,
                    "level_id": order_record.level_id,
                }
        # Emit structured event AFTER commit
        try:
            get_structured_logger().emit("order_created", **event_data)
        except Exception:
            pass
        # Emit lifecycle event
        if self._lifecycle_writer:
            try:
                qc = self._get_quote_context(market, evt.trading_pair)
                lc_event = LifecycleEvent(
                    event_type="submit_acked",
                    connector=market.display_name,
                    trading_pair=evt.trading_pair,
                    client_order_id=evt.order_id,
                    exchange_order_id=exchange_order_id,
                    trade_type=trade_type_str,
                    order_type=evt.type.name,
                    price=str(evt.price),
                    amount=str(evt.amount),
                    position_action=evt.position if evt.position else None,
                    controller_id=event_data.get("controller_id"),
                    executor_id=event_data.get("executor_id"),
                    level_id=event_data.get("level_id"),
                    **qc,
                )
                self._lifecycle_writer.write(lc_event)
            except Exception:
                pass

    def _did_fill_order(self,
                        event_tag: int,
                        market: ConnectorBase,
                        evt: OrderFilledEvent):
        if threading.current_thread() != threading.main_thread():
            self._ev_loop.call_soon_threadsafe(self._did_fill_order, event_tag, market, evt)
            return

        fee_in_quote = self._fee_in_quote(
            evt.trade_fee, evt.trading_pair, evt.price, evt.amount, max_fee=self._MAX_FILL_FEE_IN_QUOTE)
        fills = self._pending_fills.setdefault((market.display_name, evt.order_id), {})
        fills.setdefault(evt.exchange_trade_id, _FillToWrite(
            evt, fee_in_quote, self._exchange_order_id_for_event(market, evt),
            self._tracked_order(market, evt.order_id), self.db_timestamp))
        first = next(iter(fills.values())).event
        record = f"trade {first.exchange_trade_id} of order {evt.order_id} on {market.display_name}"
        self._write_or_keep(record, first, partial(self._write_fill, event_tag, market, evt.order_id))

    def _write_fill(self, event_tag: int, market: ConnectorBase, order_id: str):
        event_type: MarketEvent = self.market_event_tag_map[event_tag]
        fills = self._pending_fills[market.display_name, order_id]
        persisted = []
        try:
            with self._sql_manager.get_new_session() as session, session.begin():
                for evt, fee_in_quote, exchange_order_id, tracked_order, received_timestamp_ms in fills.values():
                    # A duplicate in a batch must not roll back the other fills and advance their checkpoint.
                    if len(fills) > 1 and session.get(TradeFill, (market.display_name, order_id, evt.exchange_trade_id)):
                        continue
                    base_asset, quote_asset = evt.trading_pair.split("-")
                    timestamp = self._seconds_to_ms(evt.timestamp) or received_timestamp_ms
                    # Try to find the order record, and update it if necessary.
                    order_record: Optional[Order] = session.query(Order).filter(Order.id == order_id).one_or_none()
                    if order_record is not None:
                        # A delayed fill is still accounting evidence, but does not reopen an
                        # order whose terminal lifecycle event was already recorded.
                        terminal_statuses = {event.name for event in self._LIFECYCLE_EVENT_MAP}
                        if order_record.last_status not in terminal_statuses:
                            order_record.last_status = event_type.name
                        order_record.last_update_timestamp = max(order_record.last_update_timestamp, timestamp)
                        self._fill_in_exchange_order_id(market, order_record, exchange_order_id)

                    # Order status and trade fill record should be added even if the order record is not found, because it's
                    # possible for fill event to come in before the order created event for market orders.
                    order_status: OrderStatus = OrderStatus(order_id=order_id,
                                                            timestamp=timestamp,
                                                            status=event_type.name,
                                                            exchange_order_id=exchange_order_id,
                                                            bot_run_id=self._bot_run_id)
                    trade_fill_record: TradeFill = TradeFill(
                        config_file_path=self.config_file_path,
                        strategy=self.strategy_name,
                        market=market.display_name,
                        symbol=evt.trading_pair,
                        base_asset=base_asset,
                        quote_asset=quote_asset,
                        timestamp=timestamp,
                        order_id=order_id,
                        trade_type=evt.trade_type.name,
                        order_type=evt.order_type.name,
                        price=evt.price,
                        amount=evt.amount,
                        leverage=evt.leverage if evt.leverage else 1,
                        trade_fee=evt.trade_fee.to_json(),
                        trade_fee_in_quote=fee_in_quote,
                        exchange_trade_id=evt.exchange_trade_id,
                        position=evt.position if evt.position else PositionAction.NIL.value,
                        exchange_order_id=exchange_order_id,
                        received_timestamp_ms=received_timestamp_ms,
                        bot_run_id=self._bot_run_id,
                    )
                    # Enrich with provenance data from the in-flight order tracker
                    try:
                        if tracked_order is None:
                            tracked_order = market._order_tracker.all_orders.get(order_id)
                        if tracked_order is None:
                            tracked_order = market._order_tracker._lost_orders.get(order_id)
                        trade_update = None
                        if tracked_order is not None:
                            trade_update = tracked_order.order_fills.get(evt.exchange_trade_id)
                        if trade_update is None:
                            # The tracker did not raise this event. The connector rebuilt the fill from the trade
                            # history of the exchange, and such an event carries the exchange's own fill time. An
                            # event of the tracker carries the local clock instead.
                            trade_fill_record.exchange_timestamp_ms = self._seconds_to_ms(evt.timestamp)
                        if tracked_order is not None:
                            if trade_update is not None:
                                trade_fill_record.exchange_timestamp_ms = self._seconds_to_ms(trade_update.fill_timestamp)
                                trade_fill_record.received_timestamp_ms = getattr(trade_update, 'received_timestamp_ms', None) or received_timestamp_ms
                                trade_fill_record.liquidity_role = "taker" if trade_update.is_taker else "maker"
                            # Prefer source_channel from TradeUpdate if available, else fall back to fill_sources
                            if trade_update is not None and getattr(trade_update, 'source_channel', None):
                                trade_fill_record.source_channel = trade_update.source_channel
                            else:
                                trade_fill_record.source_channel = tracked_order.fill_sources.get(
                                    evt.exchange_trade_id, "unknown")
                            # Propagate controller/executor/level IDs
                            trade_fill_record.controller_id = tracked_order.controller_id
                            trade_fill_record.executor_id = tracked_order.executor_id
                            trade_fill_record.level_id = getattr(tracked_order, 'level_id', None)
                            order_status.level_id = getattr(tracked_order, 'level_id', None)
                    except Exception:
                        pass  # Never let provenance enrichment break fill recording

                    # Enrich OrderStatus with receive timestamp
                    order_status.received_timestamp_ms = received_timestamp_ms

                    session.add(order_status)
                    session.add(trade_fill_record)

                    event_data = {
                        "order_id": order_id,
                        "exchange_trade_id": evt.exchange_trade_id,
                        "trading_pair": evt.trading_pair,
                        "trade_type": evt.trade_type.name,
                        "order_type": evt.order_type.name,
                        "price": str(evt.price),
                        "amount": str(evt.amount),
                        "exchange_order_id": trade_fill_record.exchange_order_id,
                        "exchange_timestamp_ms": trade_fill_record.exchange_timestamp_ms,
                        "received_timestamp_ms": trade_fill_record.received_timestamp_ms,
                        "liquidity_role": trade_fill_record.liquidity_role,
                        "source_channel": trade_fill_record.source_channel,
                        "controller_id": trade_fill_record.controller_id,
                        "executor_id": trade_fill_record.executor_id,
                        "connector": market.display_name,
                        "fee_json": evt.trade_fee.to_json(),
                    }
                    persisted.append((evt, event_data))
                self.save_market_states(self._config_file_path, market, session=session, filled_order_id=order_id)
                for evt, _ in persisted:
                    market.add_trade_fills_from_market_recorder({
                        TradeFillOrderDetails(market.display_name, evt.exchange_trade_id, evt.trading_pair)})
        except IntegrityError as integrity_error:
            # ONLY a duplicate TradeFill (its primary key is market, order_id, exchange_trade_id) is
            # benign here -- the fill is already recorded. ANY OTHER integrity error (a foreign-key or
            # NOT NULL violation, a different table, etc.) MUST propagate unchanged so a real fault is
            # never silently masked. This keeps _did_fill_order behaviour identical to before for every
            # other connector (e.g. MEXC, Kraken) on every path except the exact duplicate-fill case.
            _err = str(integrity_error).lower()
            is_duplicate_trade_fill = ("unique" in _err or "duplicate" in _err) and "tradefill" in _err
            if not is_duplicate_trade_fill or len(fills) != 1:
                raise
            # The transaction is rolled back by the context manager; re-checkpoint the market states in a
            # SEPARATE session so a benign duplicate never silently skips save_market_states (which
            # previously aborted together with the failed transaction). The exchange order ID that this
            # report may have been the first to name was rolled back too, so it is filled in again.
            self.logger().debug(
                f"Duplicate TradeFill ignored for order {order_id} trade {evt.exchange_trade_id} "
                f"({evt.trading_pair}); market-state checkpoint preserved.")
            try:
                with self._sql_manager.get_new_session() as recovery_session:
                    with recovery_session.begin():
                        order_record = recovery_session.get(Order, order_id)
                        if order_record is not None:
                            self._fill_in_exchange_order_id(market, order_record, exchange_order_id)
                        self.save_market_states(self._config_file_path, market, session=recovery_session,
                                                filled_order_id=order_id)
            except Exception:
                self.logger().warning(
                    "Failed to re-save market states after a duplicate fill.", exc_info=True)
            persisted.clear()
        del self._pending_fills[market.display_name, order_id]
        for evt, event_data in persisted:
            self._emit_persisted_fill(market, evt, event_data)

    def _emit_persisted_fill(self, market: ConnectorBase, evt: OrderFilledEvent, event_data: dict):
        order_id = evt.order_id
        # Emit structured event AFTER commit
        try:
            get_structured_logger().emit("trade_fill_persisted", **event_data)
        except Exception:
            pass
        # Emit lifecycle event for fill
        if self._lifecycle_writer:
            try:
                # Get tracked_order for cum_fill_qty
                _tracked = None
                try:
                    _tracked = market._order_tracker.all_orders.get(order_id)
                    if _tracked is None:
                        _tracked = market._order_tracker._lost_orders.get(order_id)
                except Exception:
                    pass
                qc = self._get_quote_context(market, evt.trading_pair)
                lc_event = LifecycleEvent(
                    event_type="fill",
                    connector=market.display_name,
                    trading_pair=evt.trading_pair,
                    client_order_id=order_id,
                    exchange_order_id=event_data.get("exchange_order_id"),
                    exchange_trade_id=evt.exchange_trade_id,
                    trade_type=evt.trade_type.name,
                    order_type=evt.order_type.name,
                    price=str(evt.price),
                    amount=str(evt.amount),
                    cum_fill_qty=str(_tracked.executed_amount_base) if _tracked else None,
                    fee_json=evt.trade_fee.to_json(),
                    fee_in_quote=str(event_data.get("fee_in_quote")) if event_data.get("fee_in_quote") else None,
                    liquidity_role=event_data.get("liquidity_role"),
                    source_channel=event_data.get("source_channel"),
                    exchange_ts_ms=event_data.get("exchange_timestamp_ms"),
                    received_ts_ms=event_data.get("received_timestamp_ms"),
                    controller_id=event_data.get("controller_id"),
                    executor_id=event_data.get("executor_id"),
                    level_id=event_data.get("level_id") if "level_id" in event_data else None,
                    **qc,
                )
                self._lifecycle_writer.write(lc_event)
            except Exception:
                pass

    def _did_complete_funding_payment(self,
                                      event_tag: int,
                                      market: ConnectorBase,
                                      evt: FundingPaymentCompletedEvent):
        if threading.current_thread() != threading.main_thread():
            self._ev_loop.call_soon_threadsafe(self._did_complete_funding_payment, event_tag, market, evt)
            return

        timestamp: float = evt.timestamp

        with self._sql_manager.get_new_session() as session:
            with session.begin():
                # Try to find the funding payment has been recorded already.
                payment_record: Optional[FundingPayment] = session.query(FundingPayment).filter(
                    FundingPayment.timestamp == timestamp).one_or_none()
                if payment_record is None:
                    funding_payment_record: FundingPayment = FundingPayment(timestamp=timestamp,
                                                                            config_file_path=self.config_file_path,
                                                                            market=market.display_name,
                                                                            rate=evt.funding_rate,
                                                                            symbol=evt.trading_pair,
                                                                            amount=float(evt.amount))
                    session.add(funding_payment_record)

    @staticmethod
    def _csv_matches_header(file_path: str, header: tuple) -> bool:
        df = pd.read_csv(file_path, header=None)
        return tuple(df.iloc[0].values) == header

    def append_to_csv(self, trade: TradeFill):
        csv_filename = "trades_" + trade.config_file_path[:-4] + ".csv"
        csv_path = os.path.join(data_path(), csv_filename)

        field_names = tuple(trade.attribute_names_for_file_export())
        field_data = tuple(getattr(trade, attr) for attr in field_names)

        # adding extra field "age"
        # // indicates order is a paper order so 'n/a'. For real orders, calculate age.
        age = pd.Timestamp(int((trade.timestamp * 1e-3) - (trade.order.creation_timestamp * 1e-3)), unit='s').strftime(
            '%H:%M:%S') if (trade.order is not None and "//" not in trade.order_id) else "n/a"
        field_names += ("age",)
        field_data += (age,)

        if (os.path.exists(csv_path) and (not self._csv_matches_header(csv_path, field_names))):
            move(csv_path, csv_path[:-4] + '_old_' + pd.Timestamp.utcnow().strftime("%Y%m%d-%H%M%S") + ".csv")

        if not os.path.exists(csv_path):
            df_header = pd.DataFrame([field_names])
            df_header.to_csv(csv_path, mode='a', header=False, index=False)
        df = pd.DataFrame([field_data])
        df.to_csv(csv_path, mode='a', header=False, index=False)

    def _update_order_status(self,
                             event_tag: int,
                             market: ConnectorBase,
                             evt: Union[OrderCancelledEvent,
                                        MarketOrderFailureEvent,
                                        BuyOrderCompletedEvent,
                                        SellOrderCompletedEvent,
                                        OrderExpiredEvent]):
        if threading.current_thread() != threading.main_thread():
            self._ev_loop.call_soon_threadsafe(self._update_order_status, event_tag, market, evt)
            return

        event_type: MarketEvent = self.market_event_tag_map[event_tag]
        # The states of the market are saved with it. If it is lost, the next start takes the order for one that is open.
        self._write_or_keep(f"{event_type.name} of order {evt.order_id} on {market.display_name}", evt, partial(
            self._write_order_status, event_type, market, evt.order_id, self._exchange_order_id_for_event(market, evt),
            self._tracked_order(market, evt.order_id), self.db_timestamp))

    def _write_order_status(self,
                            event_type: MarketEvent,
                            market: ConnectorBase,
                            order_id: str,
                            exchange_order_id: Optional[str],
                            tracked: Optional[InFlightOrder],
                            timestamp: int):
        lc_event = None
        with self._sql_manager.get_new_session() as session:
            with session.begin():
                order_record: Optional[Order] = session.query(Order).filter(Order.id == order_id).one_or_none()

                creation = self._creation_of(market, order_id)
                if order_record is None and creation in self._missed_records:
                    raise RuntimeError(f"The {creation} has to be written first")
                if order_record is not None:
                    if (market.display_name, order_id) in self._pending_fills:
                        raise RuntimeError(f"The fills of order {order_id} on {market.display_name} must be written first")
                    order_record.last_status = event_type.name
                    order_record.last_update_timestamp = timestamp
                    self._fill_in_exchange_order_id(market, order_record, exchange_order_id)
                    order_status: OrderStatus = OrderStatus(order_id=order_id,
                                                            timestamp=timestamp,
                                                            status=event_type.name,
                                                            exchange_order_id=exchange_order_id,
                                                            received_timestamp_ms=timestamp,
                                                            bot_run_id=self._bot_run_id)
                    # Enrich with tracked order data if available
                    if tracked is not None:
                        order_status.level_id = getattr(tracked, 'level_id', None)
                    session.add(order_status)
                    self.save_market_states(self._config_file_path, market, session=session)
                    if self._lifecycle_writer:
                        try:
                            lc_type = self._LIFECYCLE_EVENT_MAP.get(event_type, event_type.name)
                            lc_event = LifecycleEvent(
                                event_type=lc_type,
                                connector=market.display_name,
                                trading_pair=order_record.symbol,
                                client_order_id=order_id,
                                exchange_order_id=self._known_exchange_order_id(order_record.exchange_order_id),
                                trade_type=order_record.trade_type,
                                controller_id=order_record.controller_id,
                                executor_id=order_record.executor_id,
                                level_id=getattr(order_record, 'level_id', None),
                            )
                        except Exception:
                            pass
        # Emit lifecycle event AFTER commit, so that one that has to be written again is emitted once
        if lc_event is not None:
            try:
                self._lifecycle_writer.write(lc_event)
            except Exception:
                pass

    def _did_cancel_order(self,
                          event_tag: int,
                          market: ConnectorBase,
                          evt: OrderCancelledEvent):
        self._update_order_status(event_tag, market, evt)

    def _did_fail_order(self,
                        event_tag: int,
                        market: ConnectorBase,
                        evt: MarketOrderFailureEvent):
        self._update_order_status(event_tag, market, evt)

    def _did_complete_order(self,
                            event_tag: int,
                            market: ConnectorBase,
                            evt: Union[BuyOrderCompletedEvent, SellOrderCompletedEvent]):
        self._update_order_status(event_tag, market, evt)

    def _did_expire_order(self,
                          event_tag: int,
                          market: ConnectorBase,
                          evt: OrderExpiredEvent):
        self._update_order_status(event_tag, market, evt)

    def _did_update_range_position(self,
                                   event_tag: int,
                                   connector: ConnectorBase,
                                   evt: Union[RangePositionLiquidityAddedEvent, RangePositionLiquidityRemovedEvent]):
        if threading.current_thread() != threading.main_thread():
            self._ev_loop.call_soon_threadsafe(self._did_update_range_position, event_tag, connector, evt)
            return

        timestamp: int = self.db_timestamp
        event_type: MarketEvent = self.market_event_tag_map[event_tag]

        # Determine order_action based on event type
        order_action = None
        if event_type == MarketEvent.RangePositionLiquidityAdded:
            order_action = "ADD"
        elif event_type == MarketEvent.RangePositionLiquidityRemoved:
            order_action = "REMOVE"

        # Calculate trade_fee_in_quote similar to _did_fill_order
        trading_pair = getattr(evt, 'trading_pair', None)
        mid_price = Decimal(str(getattr(evt, 'mid_price', 0) or 0))
        base_amount = Decimal(str(getattr(evt, 'base_amount', 0) or 0))
        # A mid price of zero means that there was none. With NaN in its place, a fee that needs the price comes out
        # as unavailable, and a fee that does not need it is still converted.
        fee_price = mid_price if mid_price.is_finite() and mid_price > 0 else Decimal("NaN")
        fee_in_quote = self._fee_in_quote(
            evt.trade_fee, trading_pair, fee_price, base_amount, max_fee=self._MAX_RANGE_FEE_IN_QUOTE)

        with self._sql_manager.get_new_session() as session:
            with session.begin():
                rp_update: RangePositionUpdate = RangePositionUpdate(
                    hb_id=evt.order_id,
                    timestamp=timestamp,
                    tx_hash=evt.exchange_order_id,
                    token_id=getattr(evt, 'token_id', 0) or 0,
                    trade_fee=evt.trade_fee.to_json(),
                    trade_fee_in_quote=float(fee_in_quote) if fee_in_quote is not None else None,
                    # P&L tracking fields
                    config_file_path=self._config_file_path,
                    market=connector.display_name,
                    order_action=order_action,
                    trading_pair=trading_pair,
                    position_address=getattr(evt, 'position_address', None),
                    lower_price=float(getattr(evt, 'lower_price', 0) or 0),
                    upper_price=float(getattr(evt, 'upper_price', 0) or 0),
                    mid_price=float(mid_price),
                    base_amount=float(base_amount),
                    quote_amount=float(getattr(evt, 'quote_amount', 0) or 0),
                    base_fee=float(getattr(evt, 'base_fee', 0) or 0),
                    quote_fee=float(getattr(evt, 'quote_fee', 0) or 0),
                    # Rent tracking: position_rent on ADD, position_rent_refunded on REMOVE
                    position_rent=float(getattr(evt, 'position_rent', 0) or 0),
                    position_rent_refunded=float(getattr(evt, 'position_rent_refunded', 0) or 0),
                )
                session.add(rp_update)
                self.save_market_states(self._config_file_path, connector, session=session)

    @staticmethod
    async def _sleep(delay):
        """
        A wrapper function that facilitates patching the sleep in unit tests without affecting the asyncio module
        """
        await asyncio.sleep(delay)
