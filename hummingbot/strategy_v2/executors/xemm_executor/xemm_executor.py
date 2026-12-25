import asyncio
import logging
from collections import defaultdict
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

from hummingbot.connector.connector_base import ConnectorBase, Union
from hummingbot.connector.gateway.gateway_base import GatewayBase
from hummingbot.connector.utils import split_hb_trading_pair
from hummingbot.core.data_type.common import OrderType, PositionAction, PriceType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
from hummingbot.core.data_type.order_candidate import OrderCandidate
from hummingbot.core.event.events import (
    BuyOrderCompletedEvent,
    BuyOrderCreatedEvent,
    MarketOrderFailureEvent,
    OrderCancelledEvent,
    OrderFilledEvent,
    SellOrderCompletedEvent,
    SellOrderCreatedEvent,
)
from hummingbot.core.rate_oracle.rate_oracle import RateOracle
from hummingbot.core.rate_oracle.utils import usable_rate
from hummingbot.logger import HummingbotLogger
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.executors.executor_base import ExecutorBase
from hummingbot.strategy_v2.executors.validation import are_tokens_interchangeable
from hummingbot.strategy_v2.executors.xemm_executor.data_types import (
    CONNECTORS_THAT_BUY_FOR_A_QUOTE_AMOUNT,
    XEMMExecutorConfig,
)
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType, TrackedOrder


class XEMMExecutor(ExecutorBase):
    _logger = None

    @classmethod
    def logger(cls) -> HummingbotLogger:
        if cls._logger is None:
            cls._logger = logging.getLogger(__name__)
        return cls._logger

    @staticmethod
    def _are_tokens_interchangeable(first_token: str, second_token: str):
        return are_tokens_interchangeable(first_token, second_token)

    def is_arbitrage_valid(self, pair1, pair2):
        base_asset1, _ = split_hb_trading_pair(pair1)
        base_asset2, _ = split_hb_trading_pair(pair2)
        return self._are_tokens_interchangeable(base_asset1, base_asset2)

    def __init__(self, strategy: StrategyV2Base, config: XEMMExecutorConfig, update_interval: float = 1.0,
                 max_retries: int = 10):
        # The markets being interchangeable is validated by XEMMExecutorConfig.
        self.config = config
        self.rate_oracle = RateOracle.get_instance()
        if config.maker_side == TradeType.BUY:
            self.maker_connector = config.buying_market.connector_name
            self.maker_trading_pair = config.buying_market.trading_pair
            self.maker_order_side = TradeType.BUY
            self.taker_connector = config.selling_market.connector_name
            self.taker_trading_pair = config.selling_market.trading_pair
            self.taker_order_side = TradeType.SELL
        else:
            self.maker_connector = config.selling_market.connector_name
            self.maker_trading_pair = config.selling_market.trading_pair
            self.maker_order_side = TradeType.SELL
            self.taker_connector = config.buying_market.connector_name
            self.taker_trading_pair = config.buying_market.trading_pair
            self.taker_order_side = TradeType.BUY

        # Set up quote conversion pair
        _, maker_quote = split_hb_trading_pair(self.maker_trading_pair)
        _, taker_quote = split_hb_trading_pair(self.taker_trading_pair)
        self.quote_conversion_pair = f"{taker_quote}-{maker_quote}"

        taker_connector = strategy.connectors[self.taker_connector]
        if not self.is_amm_connector(exchange=self.taker_connector):
            if OrderType.MARKET not in taker_connector.supported_order_types():
                raise ValueError(f"{self.taker_connector} does not support market orders.")
        # Each of these is None while it is not known. It is never estimated, and never zero instead.
        self._taker_result_price: Optional[Decimal] = None
        self._maker_target_price: Optional[Decimal] = None
        self._tx_cost: Optional[Decimal] = None
        self._tx_cost_pct: Optional[Decimal] = None
        self._quote_rate: Optional[Decimal] = None  # of the quote asset of the taker, in that of the maker
        self._current_trade_profitability: Optional[Decimal] = None
        self.maker_order = None
        self.taker_order = None
        self._maker_cancel_timestamp: Optional[float] = None  # when the cancel of the maker order was asked for first
        self.failed_orders = []  # and the maker orders that were cancelled. Each can have traded a part of the amount
        self._failed_taker_orders: List[TrackedOrder] = []  # those of the failed orders that were a hedge
        self._degenerate_target_warning_ts: float = 0.0
        self._fees_by_side: Dict[TradeType, Dict] = defaultdict(dict)  # see _known_fee
        super().__init__(strategy=strategy,
                         connectors=[config.buying_market.connector_name, config.selling_market.connector_name],
                         config=config, update_interval=update_interval, max_retries=max_retries)

    async def validate_sufficient_balance(self):
        mid_price = self.get_price(self.maker_connector, self.maker_trading_pair,
                                   price_type=PriceType.MidPrice)
        maker_order_candidate = OrderCandidate(
            trading_pair=self.maker_trading_pair,
            is_maker=True,
            order_type=OrderType.LIMIT,
            order_side=self.maker_order_side,
            amount=self.config.order_amount,
            price=mid_price,)
        taker_order_candidate = OrderCandidate(
            trading_pair=self.taker_trading_pair,
            is_maker=False,
            order_type=OrderType.MARKET,
            order_side=self.taker_order_side,
            amount=self.config.order_amount,
            price=mid_price,)
        maker_adjusted_candidate = self.adjust_order_candidates(self.maker_connector, [maker_order_candidate])[0]
        taker_adjusted_candidate = self.adjust_order_candidates(self.taker_connector, [taker_order_candidate])[0]
        if maker_adjusted_candidate.amount == Decimal("0") or taker_adjusted_candidate.amount == Decimal("0"):
            self.close_type = CloseType.INSUFFICIENT_BALANCE
            self.logger().error("Not enough budget to open position.")
            self.stop()

    async def control_task(self):
        self._settle_orders()
        both_filled = all(orders and self._is_leg_filled(orders, self.config.order_amount, connector_name)
                          for orders, connector_name in ((self._maker_orders, self.maker_connector),
                                                         (self._taker_orders, self.taker_connector)))
        if self._is_past_retry_limit and not both_filled:
            return  # no more orders; evaluate_max_retries ends the executor, or says why it waits
        if self.status == RunnableStatus.RUNNING:
            prices_ok = await self.update_prices_and_tx_costs()
            if self.status != RunnableStatus.RUNNING:
                return  # the maker order has filled while the prices were read
            if self.maker_order and (self._maker_cancel_timestamp is not None or not self._are_prices_known):
                self._cancel_maker_order("what the trade would earn is not known")
            elif prices_ok:
                await self.control_maker_order()
        elif self.status == RunnableStatus.SHUTTING_DOWN:
            await self.control_shutdown_process()

    @property
    def _are_prices_known(self) -> bool:
        """Whether a maker order can be judged: by the price of the hedge, its cost, and the rate between the quotes."""
        return None not in (self._taker_result_price, self._tx_cost_pct, self._quote_rate)

    @property
    def _maker_orders(self) -> List[TrackedOrder]:
        return [self.maker_order] if self.maker_order else []

    @property
    def _ended_maker_orders(self) -> List[TrackedOrder]:
        """The maker orders before the current one, which have failed or were cancelled. Nothing hedges their fills."""
        return [order for order in self.failed_orders if order not in self._failed_taker_orders]

    @property
    def _has_earlier_maker_fill(self) -> bool:
        return any(self._executed_base(order, self.maker_connector) > Decimal("0")
                   for order in self._ended_maker_orders)

    @property
    def _taker_orders(self) -> List[TrackedOrder]:
        """Every hedge, the current one last. The failed ones can have traded a part of the amount."""
        current = [self.taker_order] if self.taker_order else []
        return [order for order in self._failed_taker_orders if order not in current] + current

    def _settle_orders(self):
        """
        Deal with what no event says: the creation event of an order was missed, a lost order has filled, or the
        connector has dropped it.
        """
        if self.is_closed:
            return
        for tracked, connector_name in ((self.maker_order, self.maker_connector),
                                        (self.taker_order, self.taker_connector)):
            if tracked and tracked not in self.failed_orders and self._order_tracker_of(connector_name) is not None:
                self._attach_order(tracked, connector_name=connector_name)
                self._settle_order(tracked, connector_name)

    def _settle_order(self, tracked: TrackedOrder, connector_name: str, has_failed: bool = False):
        """
        A maker order that has filled is hedged, and an order that has failed is replaced, as is a maker order that was
        cancelled. One that is lost, or whose state is unknown, can still fill. It is kept, and not replaced.
        """
        is_maker = tracked is self.maker_order
        if self._is_leg_filled(
                self._maker_orders if is_maker else self._taker_orders, self.config.order_amount, connector_name):
            if is_maker:
                self._hedge_maker_order()
        elif self._is_lost(tracked.order_id, connector_name):
            self._repeat_warning(
                f"Executor {self.config.id}: {connector_name} has lost order {tracked.order_id}, which can still fill. "
                f"Keeping it, without a replacement, until the connector says what became of it or the bot stops.")
        elif is_maker and self.taker_order is not None:
            return  # it is hedged, and no maker order follows it
        elif has_failed or (self._is_finished(tracked, connector_name) and tracked.order.is_failure):
            self._replace_failed_order(tracked)
        elif is_maker and self._is_finished(tracked, connector_name) and tracked.order.is_cancelled:
            # That is no failure, so it is no retry. What it has filled, also if it is reported later, stays on record.
            self.failed_orders.append(tracked)
            self.maker_order = None

    def _hedge_maker_order(self):
        """Its completion event and _settle_orders can both say that the maker order has filled. It is hedged once."""
        if self.taker_order is None:
            self.logger().info(f"Maker order {self.maker_order.order_id} completed. Executing taker order.")
            self.place_taker_order()
            self._status = RunnableStatus.SHUTTING_DOWN

    def _replace_failed_order(self, tracked: TrackedOrder):
        """Nothing more of the order can fill. The next maker order waits for a price, and the next hedge does not."""
        self.failed_orders.append(tracked)
        self._current_retries += 1
        if tracked is self.maker_order:
            self.maker_order = None
        else:
            self._failed_taker_orders.append(tracked)
            if not self._is_past_retry_limit:
                self.place_taker_order()

    @property
    def _is_past_retry_limit(self) -> bool:
        return self._current_retries > self._max_retries

    def _owns_order_or_fill(self) -> bool:
        """Whether an order of either leg can still fill, or has filled. A lost order has not failed for certain."""
        if any(order and order not in self.failed_orders for order in (self.maker_order, self.taker_order)):
            return True
        return any(
            self._executed_base(order, self.taker_connector if order in self._failed_taker_orders
                                else self.maker_connector) > Decimal("0") for order in self.failed_orders)

    def evaluate_max_retries(self):
        """
        FAILED means that nothing has filled and nothing can fill any more. Otherwise the executor places no more
        orders, and stays until the bot stops: a position on two markets cannot be handed over as a held one.
        """
        if self.is_closed or not self._is_past_retry_limit:
            return
        if not self._owns_order_or_fill():
            super().evaluate_max_retries()
            return
        self._repeat_warning(
            f"Executor {self.config.id}: max retries ({self._max_retries}) exceeded, but one of its orders on "
            f"{self.maker_connector} or {self.taker_connector} has filled or can still fill. It places no more orders, "
            f"and the position it has may be open. Check it on both exchanges.")

    async def control_maker_order(self):
        if self.maker_order is None:
            if not self._is_past_retry_limit:  # the last one can have failed while the prices were read
                await self.create_maker_order()
        elif not self._is_lost(self.maker_order.order_id, self.maker_connector):
            await self.control_update_maker_order()

    async def update_prices_and_tx_costs(self) -> bool:
        """
        Refresh the taker quote and the maker target price. Returns False (and skips
        maker placement this tick) when the target-price denominator is degenerate:
        with target_profitability + tx_cost_pct >= 1 the maker price would explode to
        infinity or flip sign. It also returns False when a price, a cost or a rate is
        not known (see _are_prices_known). No number from before stands in for it.
        """
        self._taker_result_price = await self._get_taker_price()
        try:
            self._quote_rate = await self.get_quote_asset_conversion_rate()
        except Exception as e:
            self._quote_rate = None
            self._repeat_warning(f"Executor {self.config.id}: no maker order without a rate between the quotes: {e}")
        if self._taker_result_price is None or self._quote_rate is None:
            self._tx_cost = self._tx_cost_pct = None  # the cost of an order depends on its price
        else:
            await self.update_tx_costs()
        if not self._are_prices_known:
            self._maker_target_price = self._current_trade_profitability = None
            return False
        if self.taker_order_side == TradeType.BUY:
            # Maker is SELL: profitability = (maker_price - taker_price) / maker_price
            # To achieve target: maker_price = taker_price / (1 - target_profitability - tx_cost_pct)
            denominator = Decimal("1") - self.config.target_profitability - self._tx_cost_pct
        else:
            # Maker is BUY: profitability = (taker_price - maker_price) / maker_price
            # To achieve target: maker_price = taker_price / (1 + target_profitability + tx_cost_pct)
            denominator = Decimal("1") + self.config.target_profitability + self._tx_cost_pct
        if denominator <= 0:
            now = self._strategy.current_timestamp
            if now - self._degenerate_target_warning_ts >= 30.0:
                self._degenerate_target_warning_ts = now
                self.logger().warning(
                    f"Executor {self.config.id}: degenerate maker target price denominator "
                    f"({denominator}; target_profitability={self.config.target_profitability}, "
                    f"tx_cost_pct={self._tx_cost_pct}) — skipping maker placement. "
                    f"Rate-limited to one warning per 30s.")
            return False
        # In the quote asset of the maker, as update_current_trade_profitability compares the two prices.
        self._maker_target_price = self._taker_result_price * self._quote_rate / denominator
        return True

    async def _get_taker_price(self) -> Optional[Decimal]:
        """The price of the hedge, or None if there is none. An empty order book gives NaN, and Gateway None."""
        try:
            price = usable_rate(await self.get_resulting_price_for_amount(
                connector=self.taker_connector,
                trading_pair=self.taker_trading_pair,
                is_buy=self.taker_order_side == TradeType.BUY,
                order_amount=self.config.order_amount))
            reason = f"there is no price for {self.taker_trading_pair}"
        except Exception as e:
            price, reason = None, e
        if price is None:
            self._repeat_warning(
                f"Executor {self.config.id}: no maker order without a price of the hedge on {self.taker_connector}: "
                f"{reason}")
        return price

    async def update_tx_costs(self):
        """Only called while the price of the hedge and the rate between the quotes are known."""
        base, quote = split_hb_trading_pair(trading_pair=self.config.buying_market.trading_pair)
        # Not every token with a W is a wrapped one. The cost in a token that does not exist would never be known.
        is_wrapped = base.startswith("W") and self._are_tokens_interchangeable(base, base[1:])
        base_without_wrapped = base[1:] if is_wrapped else base
        taker_fee_task = asyncio.create_task(self.get_tx_cost_in_asset(
            exchange=self.taker_connector,
            trading_pair=self.taker_trading_pair,
            order_type=OrderType.MARKET,
            is_buy=self.taker_order_side == TradeType.BUY,
            order_amount=self.config.order_amount,
            asset=base_without_wrapped,
            price=self._taker_result_price
        ))
        maker_fee_task = asyncio.create_task(self.get_tx_cost_in_asset(
            exchange=self.maker_connector,
            trading_pair=self.maker_trading_pair,
            order_type=OrderType.LIMIT,
            is_buy=self.maker_order_side == TradeType.BUY,
            order_amount=self.config.order_amount,
            asset=base_without_wrapped,
            price=self._taker_result_price * self._quote_rate  # in the quote asset of the maker
        ))

        taker_fee, maker_fee = await asyncio.gather(taker_fee_task, maker_fee_task)
        is_known = taker_fee is not None and maker_fee is not None
        self._tx_cost = taker_fee + maker_fee if is_known else None
        self._tx_cost_pct = self._tx_cost / self.config.order_amount if is_known else None

    async def get_tx_cost_in_asset(self, exchange: str, trading_pair: str, is_buy: bool, order_amount: Decimal,
                                   asset: str, price: Decimal,
                                   order_type: OrderType = OrderType.MARKET) -> Optional[Decimal]:
        """
        The cost of one leg, or None if it is not known: the network fee is not there yet, or one of the charges has
        no rate. The part that could be converted is not the cost. The price is in the quote asset of this market.
        """
        connector = self.connectors[exchange]
        try:
            if self.is_amm_connector(exchange=exchange):
                gas_cost = connector.network_transaction_fee
                if gas_cost is None:
                    raise ValueError("the network fee is not known")
                conversion_price = usable_rate(RateOracle.get_instance().get_pair_rate(f"{asset}-{gas_cost.token}"))
                if conversion_price is None:
                    raise ValueError(f"there is no rate for {asset}-{gas_cost.token}")
                cost = gas_cost.amount / conversion_price
            else:
                fee = connector.get_fee(
                    base_currency=asset,
                    quote_currency=trading_pair.split("-")[1],
                    order_type=order_type,
                    order_side=TradeType.BUY if is_buy else TradeType.SELL,
                    amount=order_amount,
                    price=price,
                    is_maker=order_type.is_limit_type(),
                )
                cost = fee.fee_amount_in_token(
                    trading_pair=trading_pair,
                    price=price,
                    order_amount=order_amount,
                    token=asset,
                )
            if not cost.is_finite():
                raise ValueError(f"it would be {cost}")
            return cost
        except Exception as e:
            self._repeat_warning(
                f"Executor {self.config.id}: no maker order while the cost of an order on {exchange} is not known: {e}")
            return None

    async def get_resulting_price_for_amount(self, connector: str, trading_pair: str, is_buy: bool,
                                             order_amount: Decimal):
        return await self.connectors[connector].get_quote_price(trading_pair, is_buy, order_amount)

    async def create_maker_order(self):
        order_id = self.place_order(
            connector_name=self.maker_connector,
            trading_pair=self.maker_trading_pair,
            order_type=OrderType.LIMIT,
            side=self.maker_order_side,
            amount=self.config.order_amount,
            price=self._maker_target_price)
        self.maker_order = TrackedOrder(order_id=order_id)
        self._maker_cancel_timestamp = None
        self.logger().info(f"Created maker order {order_id} at price {self._maker_target_price}.")

    def _cancel_maker_order(self, reason: str):
        """
        Ask to cancel the maker order. It can fill until it has ended, so it stays the maker order until then, and no
        other one is placed (see _settle_order). It is asked for on every turn, in case a request is lost: the strategy
        sends no second one while the first is under way. The connector goes on cancelling a lost order by itself.
        """
        tracked = self.maker_order
        if self._is_lost(tracked.order_id, self.maker_connector):
            return
        now = self._strategy.current_timestamp
        if self._maker_cancel_timestamp is None:
            self._maker_cancel_timestamp = now
            self.logger().info(f"Cancelling order {tracked.order_id}: {reason}.")
        elif now - self._maker_cancel_timestamp >= self._SHUTDOWN_TIMEOUT_S:
            self._repeat_warning(
                f"Executor {self.config.id}: {self.maker_connector} has not said yet that order {tracked.order_id} is "
                f"cancelled. Keeping it, without a replacement, until it does or the bot stops.")
        if not (tracked.order and tracked.order.is_pending_cancel_confirmation):
            self._strategy.cancel(self.maker_connector, self.maker_trading_pair, tracked.order_id)

    async def control_shutdown_process(self):
        # Either leg can be None here (a maker failure clears maker_order; a taker
        # re-place can fail before a TrackedOrder exists) — a None leg counts as done.
        maker_done = self.maker_order is None or self._is_done(self.maker_order, self.maker_connector)
        taker_done = self.taker_order is None or self._is_done(self.taker_order, self.taker_connector)
        if maker_done and taker_done:
            if self._has_earlier_maker_fill:
                # The hedge is only for the last maker order. As a held position, what the others have filled is in
                # the position of the maker market, and all orders of the hedge are in the one of the taker market.
                self.close_type = CloseType.POSITION_HOLD
            self.logger().info("Both orders are done, executor terminated.")
            self.stop()

    def _is_done(self, tracked: TrackedOrder, connector_name: str) -> bool:
        """
        Whether nothing more of the order can fill, and all that has filled is known. InFlightOrder.is_done also says
        so of a lost order.
        """
        if self._order_tracker_of(connector_name) is None:
            return tracked.is_done
        if not self._is_finished(tracked, connector_name):
            return False
        if self._has_all_fills(tracked, connector_name):
            return True
        self._repeat_warning(
            f"Executor {self.config.id}: it is not certain that all trades of order {tracked.order_id} on "
            f"{connector_name} are known. Waiting for them, until the bot stops at the latest.")
        return False

    def _has_all_fills(self, tracked: TrackedOrder, connector_name: str) -> bool:
        """
        Whether the trades of a finished order are known. The exchange can call it filled before it reports them. A
        swap through Gateway is a single trade, and what it moves can be a little less than what was asked for.

        Some exchanges take a market order that buys as an amount of the quote asset. A higher price buys less than was
        asked for, and a lower one more, so for such an order that amount says nothing: neither that a trade is missing,
        nor that no other one follows.
        """
        order = tracked.order
        if connector_name in CONNECTORS_THAT_BUY_FOR_A_QUOTE_AMOUNT \
                and order.order_type is OrderType.MARKET and order.trade_type is TradeType.BUY:
            has_ended_early = (order.current_state in (OrderState.CANCELED, OrderState.FAILED)
                               and not self._is_lost(tracked.order_id, connector_name))
            return has_ended_early or self._has_spent_its_budget(tracked, connector_name)
        if order.current_state not in (OrderState.FILLED, OrderState.COMPLETED):
            return True
        if isinstance(self.connectors[connector_name], GatewayBase):
            return self._executed_base(tracked, connector_name) > Decimal("0")
        return self._is_order_complete(tracked, connector_name)

    def _has_spent_its_budget(self, tracked: TrackedOrder, connector_name: str) -> bool:
        """
        Whether a hedge that buys for an amount of the quote asset is all there: the connector does not follow the order
        any more, and what is left of its expected cost does not buy another quantity step. The cheapest offers go
        first, so that step would cost at least as much as the dearest trade. Some connectors work out what to spend
        from a price of their own, which can be a little lower.

        If the price of the hedge was missing when it was placed, nobody can say what it was to cost. Then it is all
        there once the connector has let go of it, which it does 30 seconds after the exchange has called it filled.
        """
        if self._find_in_tracker(tracked.order_id, connector_name) is not None:
            return False
        order = self._with_event_fills(tracked, connector_name).order
        price = usable_rate(self._taker_result_price)  # the order itself has none
        if price is None:
            return order.executed_amount_base > Decimal("0")
        if order.executed_amount_quote <= Decimal("0"):
            return False
        unspent = Decimal("0.99") * price * order.amount - order.executed_amount_quote
        dearest_price = max(fill.fill_price for fill in order.order_fills.values())
        bought = order.executed_amount_base
        return self._is_complete(bought + unspent / dearest_price, bought, connector_name, order.trading_pair)

    @property
    def _net_profitability(self) -> Optional[Decimal]:
        if self._current_trade_profitability is None or self._tx_cost_pct is None:
            return None
        return self._current_trade_profitability - self._tx_cost_pct

    async def control_update_maker_order(self):
        await self.update_current_trade_profitability()
        if self._net_profitability < self.config.min_profitability:
            self._cancel_maker_order(f"its profitability {self._net_profitability} is below the minimum profitability "
                                     f"{self.config.min_profitability}")
        elif self._net_profitability > self.config.max_profitability:
            self._cancel_maker_order(f"its profitability {self._net_profitability} is above the maximum profitability "
                                     f"{self.config.max_profitability}")

    async def update_current_trade_profitability(self):
        """Only called while the price, the cost and the rate are known (see _are_prices_known)."""
        trade_profitability = Decimal("0")
        if self.maker_order and self.maker_order.order and self.maker_order.order.is_open:
            maker_price = self.maker_order.order.price
            # Normalize the taker price to the quote asset of the maker
            normalized_taker_price = self._taker_result_price * self._quote_rate
            if self.maker_order_side == TradeType.BUY:
                trade_profitability = (normalized_taker_price - maker_price) / maker_price
            else:
                trade_profitability = (maker_price - normalized_taker_price) / maker_price
        self._current_trade_profitability = trade_profitability
        return trade_profitability

    def process_order_created_event(self,
                                    event_tag: int,
                                    market: ConnectorBase,
                                    event: Union[BuyOrderCreatedEvent, SellOrderCreatedEvent]):
        if self._is_about(event, market, self.maker_order, self.maker_connector):
            self.logger().info(f"Maker order {event.order_id} created.")
            self.maker_order.order = self.get_in_flight_order(self.maker_connector, event.order_id)
        elif self._is_about(event, market, self.taker_order, self.taker_connector):
            self.logger().info(f"Taker order {event.order_id} created.")
            self.taker_order.order = self.get_in_flight_order(self.taker_connector, event.order_id)

    def _is_about(self, event, market, tracked: Optional[TrackedOrder], connector_name: str) -> bool:
        return tracked is not None and event.order_id == tracked.order_id and self._is_event_of(market, connector_name)

    def process_order_filled_event(self, _, market, event: OrderFilledEvent):
        """The order can have the fill already, or only the event reports it, also for an order that has failed."""
        failed_maker_orders = [order for order in self.failed_orders if order not in self._failed_taker_orders]
        for orders, connector_name, side in (
                (self._maker_orders + failed_maker_orders, self.maker_connector, self.maker_order_side),
                (self._taker_orders, self.taker_connector, self.taker_order_side)):
            tracked = next((order for order in orders if self._is_about(event, market, order, connector_name)), None)
            self._keep_event_fill(event, tracked, side, PositionAction.NIL, connector_name)

    def process_order_completed_event(self,
                                      event_tag: int,
                                      market: ConnectorBase,
                                      event: Union[BuyOrderCompletedEvent, SellOrderCompletedEvent]):
        """
        The tracker also reports an order as completed when it loses it, or when it has failed, if it is only nearly
        complete. Some quantity steps can be missing then, so such an order is left to _settle_order.
        """
        if self._is_about(event, market, self.maker_order, self.maker_connector):
            tracked = self.maker_order
            self._attach_order(tracked, is_last_chance=True, connector_name=self.maker_connector)
            if tracked.order is not None and not self._is_order_complete(tracked, self.maker_connector) \
                    and (tracked.order.is_failure or self._is_lost(tracked.order_id, self.maker_connector)):
                return
            self._hedge_maker_order()

    def place_taker_order(self):
        """Hedge the amount, apart from what the failed hedges have traded of it."""
        hedged = sum((self._executed_base(order, self.taker_connector) for order in self._failed_taker_orders),
                     Decimal("0"))
        if self._is_complete(self.config.order_amount, hedged, self.taker_connector, self.taker_trading_pair):
            return
        taker_order_id = self.place_order(
            connector_name=self.taker_connector,
            trading_pair=self.taker_trading_pair,
            order_type=OrderType.MARKET,
            side=self.taker_order_side,
            amount=self.config.order_amount - hedged)
        self.taker_order = TrackedOrder(order_id=taker_order_id)

    def process_order_canceled_event(self, _, market, event: OrderCancelledEvent):
        """
        Get the maker order, with what it has filled, while the tracker still finds it: its creation event can have been
        missed. The next turn lets go of it (see _settle_order).
        """
        if self._is_about(event, market, self.maker_order, self.maker_connector):
            self._attach_order(self.maker_order, is_last_chance=True, connector_name=self.maker_connector)

    def process_order_failed_event(self, _, market, event: MarketOrderFailureEvent):
        for tracked, connector_name in ((self.maker_order, self.maker_connector),
                                        (self.taker_order, self.taker_connector)):
            if self._is_about(event, market, tracked, connector_name) and tracked not in self.failed_orders:
                self._attach_order(tracked, is_last_chance=True, connector_name=connector_name)
                self._settle_order(tracked, connector_name, has_failed=True)
                return

    def get_custom_info(self) -> Dict:
        # Since we can't make this method async, we'll skip the profitability calculation
        # The profitability will still be shown in the status message which is async
        custom_info = {
            "side": self.config.maker_side,
            "maker_connector": self.maker_connector,
            "maker_trading_pair": self.maker_trading_pair,
            "taker_connector": self.taker_connector,
            "taker_trading_pair": self.taker_trading_pair,
            "min_profitability": self.config.min_profitability,
            "target_profitability_pct": self.config.target_profitability,
            "max_profitability": self.config.max_profitability,
            "trade_profitability": self._current_trade_profitability,
            "tx_cost": self._tx_cost,
            "tx_cost_pct": self._tx_cost_pct,
            "taker_price": self._taker_result_price,
            "maker_target_price": self._maker_target_price,
            "net_profitability": self._net_profitability,
            "order_amount": self.config.order_amount,
        }
        if self.is_closed:
            # The final record: what every order of each side has traded, and what of it the other side has not.
            (maker_base, _), (taker_base, _) = (self._traded(orders) for orders in self._orders_with_all_fills())
            known_fees, are_all_known = self._known_fees()
            custom_info.update(
                maker_filled_base=maker_base, taker_filled_base=taker_base, open_base=maker_base - taker_base,
                # None when a charge has no rate, as an order executor reports it: not known, and not zero
                cum_fees_quote=known_fees if are_all_known else None)
        return custom_info

    def early_stop(self, keep_position: bool = False):
        if self.maker_order and self.maker_order.order and self.maker_order.order.is_open:
            self.logger().info(f"Cancelling maker order {self.maker_order.order_id}.")
            self._strategy.cancel(self.maker_connector, self.maker_trading_pair, self.maker_order.order_id)
        self.close_type = CloseType.POSITION_HOLD if keep_position else CloseType.EARLY_STOP
        self.stop()

    def get_cum_fees_quote(self) -> Decimal:
        """It has to be a number, so a charge without a rate adds nothing. custom_info says that it is missing."""
        return self._known_fees()[0] if self.is_closed else Decimal("0")

    def _known_fees(self) -> Tuple[Decimal, bool]:
        """
        What is known of the fees of every maker order and every hedge, and whether that is all of them. Each charge is
        converted on its own, so one without a rate hides neither the others nor the fees of the next fills. A held
        position has the same numbers, and a later rate does not change them (see _known_fee).
        """
        maker_orders, taker_orders = self._orders_with_all_fills()
        fees = [self._known_fee(tracked.order, to_quote=True)
                for tracked in maker_orders + taker_orders if tracked.order is not None]
        return sum((known for known, _ in fees), Decimal("0")), all(is_whole_fee for _, is_whole_fee in fees)

    def _known_fee(self, order: InFlightOrder, *args, **kwargs) -> Tuple[Decimal, bool]:
        """
        Both exchanges can give the same order ID and the same trade ID, so the fees of what was bought are kept apart
        from those of what was sold. The two sides of the trade are never on the same market.
        """
        self._fees = self._fees_by_side[order.trade_type]
        return super()._known_fee(order, *args, **kwargs)

    def get_net_pnl_quote(self) -> Decimal:
        """
        What the hedge has brought in, less what the maker order has cost and every fee. If an earlier maker order has
        filled something, nothing hedges that, and it is held: it has cost money, but that is not a loss. Then only the
        amount that both sides have traded counts, each at its average price. Without a hedge, only the fees do.
        """
        if not self.is_closed:
            return Decimal("0")
        (maker_base, maker_quote), (taker_base, taker_quote) = (
            self._traded(orders) for orders in self._orders_with_all_fills())
        traded_by_both = min(maker_base, taker_base)
        profit = Decimal("0")
        if traded_by_both > Decimal("0"):
            profit = taker_quote - maker_quote
            if self._has_earlier_maker_fill:
                profit = traded_by_both * taker_quote / taker_base - traded_by_both * maker_quote / maker_base
        return profit - self.get_cum_fees_quote()

    @staticmethod
    def _traded(orders: List[TrackedOrder]) -> Tuple[Decimal, Decimal]:
        """
        What these orders have traded, in the base and in the quote asset. An order without a fill is left out: a market
        order can have no price at all, and 0 times NaN is NaN.
        """
        filled = [order for order in orders if order.executed_amount_base > Decimal("0")]
        return (sum((order.executed_amount_base for order in filled), Decimal("0")),
                sum((order.executed_amount_base * order.average_executed_price for order in filled), Decimal("0")))

    def _orders_with_all_fills(self) -> Tuple[List[TrackedOrder], List[TrackedOrder]]:
        """Every maker order, and every hedge, each with the fills that only an event reported."""
        maker_orders = self._ended_maker_orders + self._maker_orders
        return ([self._with_event_fills(order, self.maker_connector) for order in maker_orders],
                [self._with_event_fills(order, self.taker_connector) for order in self._taker_orders])

    def get_net_pnl_pct(self) -> Decimal:
        pnl_quote = self.get_net_pnl_quote()
        return pnl_quote / self.config.order_amount

    async def get_quote_asset_conversion_rate(self) -> Decimal:
        """
        Fetch the conversion rate between the quote assets of the buying and selling markets.
        Example: For M3M3/USDT and M3M3/USDC, fetch the USDC/USDT rate.
        Raises ValueError when there is no rate: without one the two prices cannot be compared.
        """
        taker_quote, maker_quote = split_hb_trading_pair(self.quote_conversion_pair)
        if taker_quote == maker_quote:
            return Decimal("1")
        conversion_rate = usable_rate(self.rate_oracle.get_pair_rate(self.quote_conversion_pair))
        if conversion_rate is None:
            raise ValueError(f"Could not fetch conversion rate for {self.quote_conversion_pair}")
        return conversion_rate

    def to_format_status(self):
        def shown(value: Optional[Decimal], as_percentage: bool = False) -> str:
            if value is None:
                return "not known"
            return f"{value * 100:.2f}%" if as_percentage else f"{value:.3f}"

        return f"""
Maker Side: {self.maker_order_side}
-----------------------------------------------------------------------------------------------------------------------
    - Maker: {self.maker_connector} {self.maker_trading_pair} | Taker: {self.taker_connector} {self.taker_trading_pair}
    - Min profitability: {self.config.min_profitability * 100:.2f}% | Target profitability: {self.config.target_profitability * 100:.2f}% | Max profitability: {self.config.max_profitability * 100:.2f}% | Current profitability: {shown(self._net_profitability, as_percentage=True)}
    - Trade profitability: {shown(self._current_trade_profitability, as_percentage=True)} | Tx cost: {shown(self._tx_cost_pct, as_percentage=True)}
    - Taker result price: {shown(self._taker_result_price)} | Tx cost: {shown(self._tx_cost)} {self.maker_trading_pair.split('-')[-1]} | Order amount (Base): {self.config.order_amount:.2f}
-----------------------------------------------------------------------------------------------------------------------
"""
