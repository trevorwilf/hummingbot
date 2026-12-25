import asyncio
import logging
from collections import defaultdict
from decimal import Decimal
from typing import Dict, List, Set, Tuple, Union

from hummingbot.connector.gateway.gateway_base import GatewayBase
from hummingbot.connector.utils import split_hb_trading_pair
from hummingbot.core.data_type.common import OrderType, PositionAction, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
from hummingbot.core.event.events import (
    BuyOrderCreatedEvent,
    MarketOrderFailureEvent,
    OrderFilledEvent,
    SellOrderCreatedEvent,
)
from hummingbot.core.rate_oracle.rate_oracle import RateOracle
from hummingbot.core.rate_oracle.utils import usable_rate
from hummingbot.logger import HummingbotLogger
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.executors.arbitrage_executor.data_types import ArbitrageExecutorConfig
from hummingbot.strategy_v2.executors.executor_base import ExecutorBase
from hummingbot.strategy_v2.executors.validation import are_tokens_interchangeable
from hummingbot.strategy_v2.executors.xemm_executor.data_types import CONNECTORS_THAT_BUY_FOR_A_QUOTE_AMOUNT
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType, TrackedOrder


class ArbitrageExecutor(ExecutorBase):
    _logger = None

    @classmethod
    def logger(cls) -> HummingbotLogger:
        if cls._logger is None:
            cls._logger = logging.getLogger(__name__)
        return cls._logger

    @staticmethod
    def _are_tokens_interchangeable(first_token: str, second_token: str):
        return are_tokens_interchangeable(first_token, second_token)

    def __init__(self,
                 strategy: StrategyV2Base,
                 config: ArbitrageExecutorConfig,
                 update_interval: float = 1.0,
                 max_retries: int = 3):
        # The markets being interchangeable is validated by ArbitrageExecutorConfig.
        super().__init__(strategy=strategy,
                         connectors=[config.buying_market.connector_name, config.selling_market.connector_name],
                         config=config, update_interval=update_interval, max_retries=max_retries)
        self.config = config
        self.buying_market = config.buying_market
        self.selling_market = config.selling_market
        self.min_profitability = config.min_profitability
        self.order_amount = config.order_amount

        # Order tracking
        self._buy_order: TrackedOrder = TrackedOrder()
        self._sell_order: TrackedOrder = TrackedOrder()
        # Failed orders that another one has replaced. They can have filled a part of their leg.
        self._replaced_buy_orders: List[TrackedOrder] = []
        self._replaced_sell_orders: List[TrackedOrder] = []
        self._failed_order_ids: Set[Tuple[str, str]] = set()  # with the connector: both can use the same order ID
        self._fees_by_side: Dict[TradeType, Dict] = defaultdict(dict)  # see _known_fee

        self._last_buy_price = Decimal("1")
        self._last_sell_price = Decimal("1")
        self._trade_pnl_pct = Decimal("0")
        self._last_tx_cost = Decimal("0")
        self._last_buy_fee = Decimal("0")
        self._last_sell_fee = Decimal("0")
        self._current_profitability = Decimal("0")
        self._amm_gas_amount = Decimal("0")
        self._amm_gas_cost = Decimal("0")

        # Quote asset conversion rate
        _, buy_quote_asset = split_hb_trading_pair(self.buying_market.trading_pair)
        _, sell_quote_asset = split_hb_trading_pair(self.selling_market.trading_pair)

        # Define the conversion trading pair (e.g., SOL/USDT or USDT/SOL)
        self.quote_conversion_pair = f"{sell_quote_asset}-{buy_quote_asset}"
        self.rate_oracle = RateOracle.get_instance()
        self._cumulative_failures = 0

    async def validate_sufficient_balance(self):
        base_asset_for_selling_exchange = self.connectors[self.selling_market.connector_name].get_available_balance(
            self.selling_market.trading_pair.split("-")[0])
        if self.order_amount > base_asset_for_selling_exchange:
            self.logger().info(f"Insufficient balance in exchange {self.selling_market.connector_name} "
                               f"to sell {self.selling_market.trading_pair.split('-')[0]} "
                               f"Actual: {base_asset_for_selling_exchange} --> Needed: {self.order_amount}")
            self.close_type = CloseType.INSUFFICIENT_BALANCE
            self.logger().error("Not enough budget to open position.")
            self.stop()
            return

        price = await self.get_resulting_price_for_amount(
            exchange=self.buying_market.connector_name,
            trading_pair=self.buying_market.trading_pair,
            is_buy=True,
            order_amount=self.order_amount)
        quote_asset_for_buying_exchange = self.connectors[self.buying_market.connector_name].get_available_balance(
            self.buying_market.trading_pair.split("-")[1])
        if self.order_amount * price > quote_asset_for_buying_exchange:
            self.logger().info(f"Insufficient balance in exchange {self.buying_market.connector_name} "
                               f"to buy {self.buying_market.trading_pair.split('-')[1]} "
                               f"Actual: {quote_asset_for_buying_exchange} --> Needed: {self.order_amount * price}")
            self.close_type = CloseType.INSUFFICIENT_BALANCE
            self.logger().error("Not enough budget to open position.")
            self.stop()
            return

    def is_arbitrage_valid(self, pair1, pair2):
        base_asset1, quote_asset1 = split_hb_trading_pair(pair1)
        base_asset2, quote_asset2 = split_hb_trading_pair(pair2)
        return self._are_tokens_interchangeable(base_asset1, base_asset2)

    def get_net_pnl_quote(self) -> Decimal:
        if self.close_type == CloseType.COMPLETED:
            buy_quote_amount, sell_quote_amount = (
                sum(order.order.executed_amount_base * order.average_executed_price
                    for order in self._with_all_fills(orders, connector_name) if order.order)
                for orders, connector_name in self._legs)
            return sell_quote_amount - buy_quote_amount - self.cum_fees_quote
        else:
            return Decimal("0")

    def _with_all_fills(self, orders: List[TrackedOrder], connector_name: str) -> List[TrackedOrder]:
        return [self._with_event_fills(order, connector_name) for order in orders]

    def get_net_pnl_pct(self) -> Decimal:
        if self.is_closed:
            if self.buy_order.order and self.buy_order.order.executed_amount_base > 0:
                return self.net_pnl_quote / self.buy_order.order.executed_amount_base
            else:
                return Decimal("0")
        else:
            return Decimal("0")

    def get_cum_fees_quote(self) -> Decimal:
        """It has to be a number, so a charge without a rate adds nothing. custom_info says that it is missing."""
        return self._known_fees()[0]

    def _known_fees(self) -> Tuple[Decimal, bool]:
        """
        What is known of the fees of both legs, and whether that is all of them. Each charge is converted on its own, so
        one without a rate hides neither the others nor the fees of the next fills. A held position has the same
        numbers, and a later rate does not change them (see _known_fee).
        """
        fees = [self._known_fee(tracked.order, to_quote=True)
                for orders, connector_name in self._legs
                for tracked in self._with_all_fills(orders, connector_name) if tracked.order is not None]
        return sum((known for known, _ in fees), Decimal("0")), all(is_whole_fee for _, is_whole_fee in fees)

    def _known_fee(self, order: InFlightOrder, *args, **kwargs) -> Tuple[Decimal, bool]:
        """
        Both exchanges can give the same order ID and the same trade ID, so the fees of what was bought are kept apart
        from those of what was sold. The two legs are never on the same market.
        """
        self._fees = self._fees_by_side[order.trade_type]
        return super()._known_fee(order, *args, **kwargs)

    @property
    def _legs(self) -> Tuple[Tuple[List[TrackedOrder], str], Tuple[List[TrackedOrder], str]]:
        """The orders of the buy leg and of the sell leg, the current one last, and the connector of each leg."""
        return (([*self._replaced_buy_orders, self.buy_order], self.buying_market.connector_name),
                ([*self._replaced_sell_orders, self.sell_order], self.selling_market.connector_name))

    @property
    def buy_order(self) -> TrackedOrder:
        return self._buy_order

    @buy_order.setter
    def buy_order(self, value: TrackedOrder):
        self._buy_order = value

    @property
    def sell_order(self) -> TrackedOrder:
        return self._sell_order

    @sell_order.setter
    def sell_order(self, value: TrackedOrder):
        self._sell_order = value

    async def get_resulting_price_for_amount(self, exchange: str, trading_pair: str, is_buy: bool,
                                             order_amount: Decimal):
        return await self.connectors[exchange].get_quote_price(trading_pair, is_buy, order_amount)

    async def control_task(self):
        if self.status == RunnableStatus.RUNNING:
            try:
                await self.update_trade_pnl_pct()
                await self.update_tx_cost()
                self._current_profitability = (self._trade_pnl_pct * self.order_amount - self._last_tx_cost) / self.order_amount
                if self._current_profitability > self.min_profitability:
                    await self.execute_arbitrage()
            except Exception as e:
                self.logger().error(f"Error calculating profitability: {e}")
        elif self.status == RunnableStatus.SHUTTING_DOWN:
            self._settle_orders()
            self.check_order_status()
            if not self.is_closed and self._cumulative_failures > self._max_retries:
                self._end_past_retry_limit()

    def _settle_orders(self):
        """
        Look up the orders whose creation event was missed, and the lost orders that the connector has dropped, which
        it does without an event. An order that is lost, or whose state is unknown, is kept, and not replaced.
        """
        for orders, connector_name in self._legs:
            leg = orders[-1]
            if self._order_tracker_of(connector_name) is None \
                    or (connector_name, leg.order_id) in self._failed_order_ids:
                continue
            self._attach_order(leg, connector_name=connector_name)
            if self._is_leg_filled(orders, self.order_amount, connector_name):
                if not self._has_all_fills(leg, connector_name):
                    self._repeat_warning(
                        f"Executor {self.config.id}: it is not certain that all trades of order {leg.order_id} on "
                        f"{connector_name} are known. Waiting for them, until the bot stops at the latest.")
                continue
            if self._is_finished(leg, connector_name) and leg.order.is_failure:
                self._replace_failed_order(leg, connector_name)
            elif self._is_lost(leg.order_id, connector_name):
                self._repeat_warning(
                    f"Executor {self.config.id}: {connector_name} has lost order {leg.order_id}, which can still fill. "
                    f"Keeping it, without a replacement, until the connector says what became of it or the bot stops.")

    def _has_all_fills(self, tracked: TrackedOrder, connector_name: str) -> bool:
        """
        Whether the trades of a finished order are known. The exchange can call it filled before it reports them. A
        swap through Gateway is a single trade, and what it moves can be a little less than what was asked for.

        Some exchanges take a market order that buys as an amount of the quote asset. A higher price buys less than was
        asked for, and a lower one more, so for such an order that amount says nothing: neither that a trade is missing,
        nor that no other one follows.
        """
        order = tracked.order
        if self._order_tracker_of(connector_name) is None or order is None:
            return True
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
        Whether a purchase for an amount of the quote asset is all there: the connector does not follow the order any
        more, and what is left of its expected cost does not buy another quantity step. The cheapest offers go first,
        so that step would cost at least as much as the dearest trade. Some connectors work out what to spend from a
        price of their own, which can be a little lower.
        """
        if self._find_in_tracker(tracked.order_id, connector_name) is not None:
            return False
        order = self._with_event_fills(tracked, connector_name).order
        price = usable_rate(order.price)
        if price is None or order.executed_amount_quote <= Decimal("0"):
            return False
        unspent = Decimal("0.99") * price * order.amount - order.executed_amount_quote
        dearest_price = max(fill.fill_price for fill in order.order_fills.values())
        bought = order.executed_amount_base
        return self._is_complete(bought + unspent / dearest_price, bought, connector_name, order.trading_pair)

    def _end_past_retry_limit(self):
        """
        FAILED means that nothing has filled and nothing can fill any more. Otherwise the executor places no more
        orders, and stays until the bot stops: a position on two markets cannot be handed over as a held one. An order
        that the exchange calls filled has filled, also while none of its trades is known.
        """
        can_fill = any(orders[-1].order_id is not None
                       and (connector_name, orders[-1].order_id) not in self._failed_order_ids
                       and not (self._is_finished(orders[-1], connector_name)
                                and self._has_all_fills(orders[-1], connector_name))
                       for orders, connector_name in self._legs)
        bought, sold = (self._executed_amount(orders, connector_name) for orders, connector_name in self._legs)
        if can_fill or bought > Decimal("0") or sold > Decimal("0"):
            self._repeat_warning(
                f"Executor {self.config.id}: max retries ({self._max_retries}) exceeded, but it has bought {bought} on "
                f"{self.buying_market.connector_name} and sold {sold} on {self.selling_market.connector_name}"
                f"{', and an order can still fill or report a fill' if can_fill else ''}. It places no more orders. "
                f"Check the position on both exchanges.")
        else:
            self.close_type = CloseType.FAILED
            self.stop()

    def _executed_amount(self, orders: List[TrackedOrder], connector_name: str) -> Decimal:
        return sum((self._executed_base(order, connector_name) for order in orders), Decimal("0"))

    def early_stop(self, keep_position: bool = False):
        self.close_type = CloseType.POSITION_HOLD if keep_position else CloseType.EARLY_STOP
        self.stop()

    def check_order_status(self):
        # The final record is made at the stop, so it has to wait for the trades of both legs.
        if all(self._is_leg_filled(orders, self.order_amount, connector_name)
               and self._has_all_fills(orders[-1], connector_name) for orders, connector_name in self._legs):
            self.close_type = CloseType.COMPLETED
            self.stop()

    async def execute_arbitrage(self):
        self._status = RunnableStatus.SHUTTING_DOWN
        self.place_buy_arbitrage_order()
        self.place_sell_arbitrage_order()

    def place_buy_arbitrage_order(self):
        # NOTE: _last_buy_price is the PRE-TRADE quote captured by update_trade_pnl_pct
        # when profitability was evaluated — the MARKET order fills at whatever the book
        # offers now, so on a re-place after a failure this price is only informational.
        self.buy_order.order_id = self.place_order(
            connector_name=self.buying_market.connector_name,
            trading_pair=self.buying_market.trading_pair,
            order_type=OrderType.MARKET,
            side=TradeType.BUY,
            amount=self.order_amount - self._executed_amount(
                self._replaced_buy_orders, self.buying_market.connector_name),
            price=self._last_buy_price,
        )

    def place_sell_arbitrage_order(self):
        # NOTE: _last_sell_price is the PRE-TRADE quote (see place_buy_arbitrage_order).
        self.sell_order.order_id = self.place_order(
            connector_name=self.selling_market.connector_name,
            trading_pair=self.selling_market.trading_pair,
            order_type=OrderType.MARKET,
            side=TradeType.SELL,
            amount=self.order_amount - self._executed_amount(
                self._replaced_sell_orders, self.selling_market.connector_name),
            price=self._last_sell_price,
        )

    async def update_tx_cost(self):
        base, quote = split_hb_trading_pair(trading_pair=self.buying_market.trading_pair)
        # TODO: also due the fact that we don't have a good rate oracle source we have to use a fixed token
        base_without_wrapped = base[1:] if base.startswith("W") else base
        buy_fee = await self.get_tx_cost_in_asset(
            exchange=self.buying_market.connector_name,
            trading_pair=self.buying_market.trading_pair,
            is_buy=True,
            order_amount=self.order_amount,
            asset=base_without_wrapped
        )
        sell_fee = await self.get_tx_cost_in_asset(
            exchange=self.selling_market.connector_name,
            trading_pair=self.selling_market.trading_pair,
            is_buy=False,
            order_amount=self.order_amount,
            asset=base_without_wrapped)
        self._last_buy_fee = buy_fee
        self._last_sell_fee = sell_fee
        self._last_tx_cost = self._last_buy_fee + self._last_sell_fee

    async def get_buy_and_sell_prices(self):
        buy_price_task = asyncio.create_task(self.get_resulting_price_for_amount(
            exchange=self.buying_market.connector_name,
            trading_pair=self.buying_market.trading_pair,
            is_buy=True,
            order_amount=self.order_amount))
        sell_price_task = asyncio.create_task(self.get_resulting_price_for_amount(
            exchange=self.selling_market.connector_name,
            trading_pair=self.selling_market.trading_pair,
            is_buy=False,
            order_amount=self.order_amount))

        buy_price, sell_price = await asyncio.gather(buy_price_task, sell_price_task)
        return buy_price, sell_price

    async def update_trade_pnl_pct(self):
        self._last_buy_price, self._last_sell_price = await self.get_buy_and_sell_prices()

        if not self._last_buy_price or not self._last_sell_price:
            raise Exception("Could not get buy and sell prices")

        # Fetch the conversion rate between quote assets
        conversion_rate = await self.get_quote_asset_conversion_rate()

        # Normalize the sell price to the same quote asset as the buy price
        normalized_sell_price = self._last_sell_price * conversion_rate

        # Calculate the profitability (PnL percentage)
        self._trade_pnl_pct = (normalized_sell_price - self._last_buy_price) / self._last_buy_price

    async def get_quote_asset_conversion_rate(self) -> Decimal:
        """
        Fetch the conversion rate between the quote assets of the buying and selling markets.
        Example: For M3M3/USDT and M3M3/SOL, fetch the SOL/USDT rate.
        Raises ValueError when there is no rate: without one the two prices cannot be compared.
        """
        # Fetch the conversion rate from the connector
        try:
            conversion_rate = self.rate_oracle.get_pair_rate(self.quote_conversion_pair)
        except Exception as e:
            self.logger().error(f"Error fetching conversion rate for {self.quote_conversion_pair}: {e}")
            raise
        if conversion_rate is None:
            raise ValueError(f"Could not fetch conversion rate for {self.quote_conversion_pair}")
        return conversion_rate

    async def get_tx_cost_in_asset(self, exchange: str, trading_pair: str, is_buy: bool, order_amount: Decimal,
                                   asset: str):
        connector = self.connectors[exchange]
        price = await self.get_resulting_price_for_amount(exchange, trading_pair, is_buy, order_amount)
        if self.is_amm_connector(exchange=exchange):
            gas_cost = connector.network_transaction_fee
            return gas_cost.amount / self.config.gas_conversion_price
        else:
            fee = connector.get_fee(
                base_currency=asset,
                quote_currency=asset,
                order_type=OrderType.MARKET,
                order_side=TradeType.BUY if is_buy else TradeType.SELL,
                amount=order_amount,
                price=price,
                is_maker=False
            )
            return fee.fee_amount_in_token(
                trading_pair=trading_pair,
                price=price,
                order_amount=order_amount,
                token=asset,
            )

    def process_order_created_event(self, _, market, event: Union[BuyOrderCreatedEvent, SellOrderCreatedEvent]):
        if self.buy_order.order_id == event.order_id and self._is_event_of(market, self.buying_market.connector_name):
            self.buy_order.order = self.get_in_flight_order(self.buying_market.connector_name, event.order_id)
            self.logger().info("Buy Order Created")
        elif self.sell_order.order_id == event.order_id \
                and self._is_event_of(market, self.selling_market.connector_name):
            self.logger().info("Sell Order Created")
            self.sell_order.order = self.get_in_flight_order(self.selling_market.connector_name, event.order_id)

    def process_order_filled_event(self, _, market, event: OrderFilledEvent):
        """The order can have the fill already, or only the event reports it, also for an order that was replaced."""
        for (orders, connector_name), side in zip(self._legs, (TradeType.BUY, TradeType.SELL)):
            if self._is_event_of(market, connector_name):
                tracked = next((order for order in orders if order.order_id == event.order_id), None)
                self._keep_event_fill(event, tracked, side, PositionAction.NIL, connector_name)

    def process_order_failed_event(self, _, market, event: MarketOrderFailureEvent):
        for orders, connector_name in self._legs:
            leg = orders[-1]
            if leg.order_id != event.order_id or not self._is_event_of(market, connector_name):
                continue
            self._attach_order(leg, is_last_chance=True, connector_name=connector_name)
            # An order the connector has only lost sight of can still fill: another one would trade the leg twice. It
            # is kept until the connector drops it (see _settle_orders).
            if not self._is_leg_filled(orders, self.order_amount, connector_name) \
                    and not self._is_lost(event.order_id, connector_name):
                self._replace_failed_order(leg, connector_name)
            return

    def _replace_failed_order(self, leg: TrackedOrder, connector_name: str):
        """Nothing more of the order can fill. Another one takes its place, for what is left of the leg."""
        # Increment BEFORE the gate: the event handler used to re-place unconditionally
        # and only the control loop (later) checked the ceiling, so a burst of failure
        # events could re-fire past max_retries at stale prices.
        self._cumulative_failures += 1
        self._failed_order_ids.add((connector_name, leg.order_id))
        if self._cumulative_failures > self._max_retries:
            return
        failed_order = TrackedOrder(leg.order_id)
        failed_order.order = leg.order
        leg.order = None
        if leg is self.buy_order:
            self._replaced_buy_orders.append(failed_order)
            self.place_buy_arbitrage_order()
        else:
            self._replaced_sell_orders.append(failed_order)
            self.place_sell_arbitrage_order()

    def get_custom_info(self) -> Dict:
        custom_info = {
            "buy_connector": self.buying_market.connector_name,
            "sell_connector": self.selling_market.connector_name,
            "buy_pair": self.buying_market.trading_pair,
            "sell_pair": self.selling_market.trading_pair,
            "buy_price": self._last_buy_price,
            "sell_price": self._last_sell_price,
            "trade_pnl_pct": self._trade_pnl_pct,
            # "amm_gas_price": self.config.gas_conversion_price,
            # "amm_gas_amount": self._amm_gas_amount,
            # "amm_gas_cost": self._amm_gas_cost,
            # "buy_fee": self._last_buy_fee,
            # "sell_fee": self._last_sell_fee,
            # "total_fee": self._last_tx_cost,
            "tx_cost_pct": self._last_tx_cost / self.order_amount,
            "profit_pct": self._current_profitability,
            "failures": self._cumulative_failures,
        }
        if self.is_closed:
            # The final record: what each leg has traded, in the assets of its own market. The prices above are quotes.
            for leg, (orders, connector_name) in zip(("buy", "sell"), self._legs):
                custom_info[f"{leg}_filled_base"] = self._executed_amount(orders, connector_name)
                custom_info[f"{leg}_filled_quote"] = sum(
                    (order.executed_amount_quote for order in self._with_all_fills(orders, connector_name)),
                    Decimal("0"))
            custom_info["open_base"] = custom_info["buy_filled_base"] - custom_info["sell_filled_base"]
            # None when a charge has no rate, as an order executor reports it: not known, and not zero
            known_fees, are_all_known = self._known_fees()
            custom_info["cum_fees_quote"] = known_fees if are_all_known else None
        return custom_info

    def to_format_status(self):
        lines = []
        if self._last_buy_price and self._last_sell_price:
            trade_pnl_pct = (self._last_sell_price - self._last_buy_price) / self._last_buy_price
            tx_cost_pct = self._last_tx_cost / self.order_amount
            base, quote = split_hb_trading_pair(trading_pair=self.buying_market.trading_pair)
            lines.extend([f"""
    Arbitrage Status: {self.status} | Close Type: {self.close_type}
    - BUY: {self.buying_market.connector_name}:{self.buying_market.trading_pair}  --> SELL: {self.selling_market.connector_name}:{self.selling_market.trading_pair} | Amount: {self.order_amount:.2f}
    - Trade PnL (%): {trade_pnl_pct * 100:.2f} % | TX Cost (%): -{tx_cost_pct * 100:.2f} % | Net PnL (%): {(trade_pnl_pct - tx_cost_pct) * 100:.2f} %
    -------------------------------------------------------------------------------
    """])
            if self.close_type == CloseType.COMPLETED:
                lines.extend([f"Total Profit (%): {self.net_pnl_pct * 100:.2f} | Total Profit ({quote}): {self.net_pnl_quote:.4f}"])
            return lines
        else:
            msg = ["There was an error while formatting the status for the executor."]
            self.logger().warning(msg)
            return lines.extend(msg)
