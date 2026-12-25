"""XEMM trades only on numbers it knows, and every order it has placed stays its own until it has ended.

A cost or a rate that is missing is not zero, and the one from before does not stand in for it. Without it no maker
order is placed, and the open one is cancelled. A maker order that is being cancelled can still fill. It is neither
replaced nor forgotten before the exchange has answered, and what any maker order has filled is in the final record.

The executor has two real order trackers, real events and a real rate oracle. Only the exchanges are missing. Each fill
costs 0.04 USDT, and an order of 1 ETH is expected to cost 0.0005 ETH on each exchange if a test does not change that.
"""
from decimal import Decimal
from test.hummingbot.strategy_v2.executors.order_executor.test_terminal_exposure import (
    MANY_POLLS,
    ExecutorOnAConnectorTestCase,
)
from test.hummingbot.strategy_v2.executors.test_retry_limit_and_fills import TwoMarketsTestCase
from test.hummingbot.strategy_v2.executors.test_seeded_and_stored_positions import OtherExecutorsAccountingTestCase
from unittest.mock import AsyncMock, MagicMock, patch

from hummingbot.connector.gateway.gateway_base import GatewayBase
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount, TradeFeeBase
from hummingbot.core.event.event_forwarder import EventForwarder
from hummingbot.core.event.events import BuyOrderCompletedEvent, MarketEvent, OrderFilledEvent
from hummingbot.core.rate_oracle.rate_oracle import RateOracle
from hummingbot.strategy_v2.executors.data_types import ConnectorPair
from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator
from hummingbot.strategy_v2.executors.xemm_executor.data_types import XEMMExecutorConfig
from hummingbot.strategy_v2.executors.xemm_executor.xemm_executor import XEMMExecutor
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType


class XEMMTestCase(TwoMarketsTestCase):
    """Buys 1 ETH on Binance with a maker order, and sells it on KuCoin. Two retries are allowed."""

    # The rate between the two quote assets is needed here.
    TWO_QUOTES = dict(selling_market=ConnectorPair(connector_name="kucoin", trading_pair="ETH-USDC"))

    def setUp(self):
        super().setUp()
        self.oracle = RateOracle(source=MagicMock())
        self.start_patch(patch.object(RateOracle, "_shared_instance", self.oracle))
        for exchange in self.markets:
            self.charge(exchange, ("ETH", "0.0005"))

    def _buy(self, connector_name, trading_pair, amount, order_type, price, position_action) -> str:
        """The order in the tracker gets the type and the price that were asked for, as that of a sale does."""
        order_id = super()._buy(connector_name, trading_pair, amount, order_type, price, position_action)
        self.sell_order_types[order_id] = order_type
        self.sell_order_prices[order_id] = price
        return order_id

    def charge(self, exchange, *fees):
        """What an order on this exchange costs from now on: a token and an amount for each charge."""
        self.markets[exchange][0].get_fee = MagicMock(return_value=AddedToCostTradeFee(
            flat_fees=[TokenAmount(token, Decimal(amount)) for token, amount in fees]))

    def quote(self, exchange, price):
        self.markets[exchange][0].get_quote_price.return_value = None if price is None else Decimal(price)

    def set_rate(self, pair, rate):
        self.oracle.set_price(pair, Decimal(rate))

    def forget_rate(self, pair):
        del self.oracle._prices[pair]

    def make_kucoin_a_swap(self):
        """An order there costs the network fee."""
        self.start_patch(patch.object(
            XEMMExecutor, "is_amm_connector", side_effect=lambda exchange: exchange == "kucoin"))

    def an_xemm(self, **config) -> XEMMExecutor:
        fields = dict(
            id="test-xemm", timestamp=1000.0, maker_side=TradeType.BUY, order_amount=Decimal("1"),
            min_profitability=Decimal("0.01"), target_profitability=Decimal("0.015"),
            max_profitability=Decimal("0.02"), **self.pairs)
        fields.update(config)
        return self.running(
            XEMMExecutor(self.strategy, XEMMExecutorConfig(**fields), update_interval=0, max_retries=2))

    async def an_open_maker_order(self, **config) -> XEMMExecutor:
        """It earns what it should, so the executor leaves it alone."""
        executor = self.an_xemm(**config)
        await self.poll(executor)
        self.at(executor.maker_connector)
        await self.open(executor.maker_order.order_id)
        await self.poll(executor, 3)
        self.strategy.cancel.assert_not_called()
        return executor

    async def an_order_that_is_being_cancelled(self) -> XEMMExecutor:
        """The price of the hedge has fallen, and the exchange has not answered yet."""
        executor = await self.an_open_maker_order()
        self.quote("kucoin", "90")
        await self.poll(executor)
        self.strategy.cancel.assert_called_once_with("binance", "ETH-USDT", "OID-BUY-1")
        return executor

    async def complete_the_trade(self, executor, maker_order_id, hedge_id):
        self.at("binance")
        await self.complete(maker_order_id)
        self.at("kucoin")
        await self.complete(hedge_id)
        await self.poll(executor)

    def assert_record(self, executor, close_type, maker, taker, fees, profit, is_every_fee_known=True):
        """What the executor reports at its end. What the maker side has traded more than the other one is open."""
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)
        info = executor.executor_info
        amounts = [info.custom_info[key] for key in ("maker_filled_base", "taker_filled_base", "open_base")]
        self.assertEqual(close_type, info.close_type)
        self.assertEqual([Decimal(maker), Decimal(taker), Decimal(maker) - Decimal(taker)], amounts)
        self.assertEqual((Decimal(fees), Decimal(profit)), (info.cum_fees_quote, info.net_pnl_quote))
        self.assertEqual(Decimal(fees) if is_every_fee_known else None, info.custom_info["cum_fees_quote"])


class TestFinalRecord(XEMMTestCase):
    async def test_has_what_a_failed_maker_order_had_filled(self):
        """0.4 ETH and their fee were in no record once the next maker order had been hedged."""
        executor = await self.an_open_maker_order()
        self.fill("OID-BUY-1", "0.4")
        await self.update("OID-BUY-1", OrderState.FAILED)
        await self.poll(executor)

        await self.complete_the_trade(executor, "OID-BUY-2", "OID-SELL-3")

        self.assert_placed(OID_BUY_2="1", OID_SELL_3="1")
        self.assert_record(executor, CloseType.POSITION_HOLD, maker="1.4", taker="1", fees="0.12", profit="-0.12")

    async def test_has_what_a_cancelled_maker_order_had_filled(self):
        """Also the part that is only reported after the next maker order was placed."""
        executor = await self.an_order_that_is_being_cancelled()
        self.fill("OID-BUY-1", "0.4")
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        self.fill_from_history("OID-BUY-1", Decimal("0.1"), trade="LATE")
        self.fill_from_history("OID-BUY-1", Decimal("0.1"), trade="LATE")  # the same trade once more

        await self.complete_the_trade(executor, "OID-BUY-2", "OID-SELL-3")

        self.assert_placed(OID_BUY_2="1", OID_SELL_3="1")
        self.assert_record(executor, CloseType.POSITION_HOLD, maker="1.5", taker="1", fees="0.16", profit="-0.16")

    async def test_has_the_profit_of_what_both_sides_have_traded(self):
        """
        The maker orders have bought 0.25 at 96 and 1 at 101, which is 1.25 for 125, or 100 each. The hedges have sold
        0.5 at 102 and 0.5 at 104, which is 1 for 103. So 1 has earned 3, less four fees, and 0.25 is open.
        """
        executor = await self.an_open_maker_order()
        self.fill("OID-BUY-1", "0.25", price=Decimal("96"))
        await self.update("OID-BUY-1", OrderState.FAILED)
        await self.poll(executor)
        await self.open("OID-BUY-2")
        self.fill("OID-BUY-2", "1", price=Decimal("101"))
        await self.update("OID-BUY-2", OrderState.FILLED)
        self.at("kucoin")
        for order_id, price, state in (
                ("OID-SELL-3", "102", OrderState.FAILED), ("OID-SELL-4", "104", OrderState.FILLED)):
            await self.open(order_id)
            self.fill(order_id, "0.5", price=Decimal(price))
            await self.update(order_id, state)
        await self.poll(executor)

        self.assert_placed(OID_BUY_2="1", OID_SELL_3="1", OID_SELL_4="0.5")
        self.assert_record(executor, CloseType.POSITION_HOLD, maker="1.25", taker="1", fees="0.16", profit="2.84")

    async def test_a_charge_without_a_rate_hides_no_other_fee(self):
        """
        The first fill costs 0.01 SOL as well, and nobody knows what a SOL is worth. That hid its 0.04 USDT, and the
        fee of the next fill. The record says that something is missing.
        """
        executor = await self.an_open_maker_order()
        ExecutorOnAConnectorTestCase.fill(self, "OID-BUY-1", Decimal("0.3"), flat_fees=[
            TokenAmount("SOL", Decimal("0.01")), TokenAmount("USDT", Decimal("0.04"))])
        self.fill("OID-BUY-1", "0.1", trade="NEXT")
        await self.update("OID-BUY-1", OrderState.FAILED)
        await self.poll(executor)

        await self.complete_the_trade(executor, "OID-BUY-2", "OID-SELL-3")

        self.assert_record(executor, CloseType.POSITION_HOLD, maker="1.4", taker="1", fees="0.16", profit="-0.16",
                           is_every_fee_known=False)

    async def test_ends_as_before_if_no_earlier_maker_order_has_filled(self):
        executor = await self.an_open_maker_order()
        await self.update("OID-BUY-1", OrderState.FAILED)
        await self.poll(executor)

        await self.complete_the_trade(executor, "OID-BUY-2", "OID-SELL-3")

        self.assert_record(executor, None, maker="1", taker="1", fees="0.08", profit="-0.08")

    async def test_has_the_fee_of_a_maker_order_that_was_never_hedged(self):
        """The fees counted only if there was a hedge."""
        executor = await self.an_open_maker_order()
        self.fill("OID-BUY-1", "0.4")

        executor.early_stop()

        self.assert_record(executor, CloseType.EARLY_STOP, maker="0.4", taker="0", fees="0.04", profit="-0.04")

    async def test_waits_for_the_trades_of_the_hedge(self):
        """The exchange calls it filled, and reports 0.6 of it later."""
        executor = await self.an_open_maker_order()
        await self.complete("OID-BUY-1")
        self.at("kucoin")
        await self.assert_waits_for_the_trades_of(executor, "OID-SELL-2")

    async def test_waits_for_the_trades_of_the_maker_order(self):
        """It is hedged at once, but the record needs what it has cost."""
        executor = await self.an_open_maker_order()

        async def complete_the_hedge():
            self.assert_placed(OID_SELL_2="1")
            self.at("kucoin")
            await self.complete("OID-SELL-2")
            self.at("binance")

        await self.assert_waits_for_the_trades_of(executor, "OID-BUY-1", meanwhile=complete_the_hedge)

    async def assert_waits_for_the_trades_of(self, executor, order_id, meanwhile=None):
        self.tracker.TRADE_FILLS_WAIT_TIMEOUT = 0.01
        if self.tracker.fetch_order(order_id) is None:
            await self.open(order_id)
        self.fill(order_id, "0.4")
        await self.update(order_id, OrderState.FILLED)
        if meanwhile is not None:
            await meanwhile()
        await self.poll(executor, MANY_POLLS)
        self.assert_is_waiting(executor)

        self.fill(order_id, "0.6", trade="LATE")
        await self.poll(executor)

        self.assert_placed(OID_SELL_2="1")
        self.assert_record(executor, None, maker="1", taker="1", fees="0.12", profit="-0.12")

    async def a_hedge_that_buys(self, amount, price, exchange, is_price_known=True, next_trade=None) -> XEMMExecutor:
        """
        The maker order has sold 1 ETH. This exchange calls the hedge filled, and this trade of it is known, or none,
        and the next one, if there is one. The connector does not follow the order any more.
        """
        self.buy_at(exchange)
        executor = await self.an_open_maker_order(maker_side=TradeType.SELL)
        if not is_price_known:
            self.quote(exchange, None)
            await self.poll(executor)
            self.strategy.cancel.assert_called_once_with("kucoin", "ETH-USDT", "OID-SELL-1")
        await self.complete("OID-SELL-1")
        self.assertEqual({"OID-SELL-1": Decimal("1"), "OID-BUY-2": Decimal("1")}, self.placed)
        self.at(exchange)
        self.tracker.TRADE_FILLS_WAIT_TIMEOUT = 0.01
        await self.open("OID-BUY-2")
        if amount is not None:
            self.fill("OID-BUY-2", amount, price=Decimal(price))
        if next_trade is not None:
            self.fill("OID-BUY-2", next_trade[0], trade="NEXT", price=Decimal(next_trade[1]))
        await self.update("OID-BUY-2", OrderState.FILLED)
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)  # as long as the connector follows the order, another trade can come

        self.tracker._cached_orders.clear()
        await self.poll(executor, 3)
        return executor

    def buy_at(self, exchange):
        """The market on which the executor buys belongs to this exchange from now on."""
        self.markets[exchange] = self.markets.pop(self.pairs["buying_market"].connector_name)
        self.strategy.connectors = {name: connector for name, (connector, _, _) in self.markets.items()}
        self.pairs["buying_market"] = ConnectorPair(connector_name=exchange, trading_pair="ETH-USDT")

    async def test_does_not_wait_for_more_than_a_hedge_could_buy(self):
        """These connectors send a market order that buys as an amount of USDT. At 125, 100 USDT buy 0.8 ETH."""
        for exchange in ("bitget", "bitmart", "coinbase_advanced_trade", "gate_io"):
            with self.subTest(exchange):
                self.placed.clear()
                for _, tracker, _ in self.markets.values():
                    tracker._cached_orders.clear()

                executor = await self.a_hedge_that_buys("0.8", price="125", exchange=exchange)

                self.assert_record(executor, None, maker="1", taker="0.8", fees="0.08", profit="-0.08")

    def set_quantity_step(self, step):
        """Both exchanges trade only multiples of it."""
        for connector, _, _ in self.markets.values():
            connector.trading_rules = {"ETH-USDT": TradingRule("ETH-USDT", min_base_amount_increment=Decimal(step))}

    async def test_does_not_wait_if_the_rest_buys_no_other_quantity_step(self):
        """
        100 USDT buy 1 ETH at 98. The other 2 USDT buy nothing if only every 0.1 ETH can be traded. All trades are
        known, but the executor waited until 99 USDT were spent, which was never.
        """
        self.set_quantity_step("0.1")

        executor = await self.a_hedge_that_buys("1", price="98", exchange="gate_io")

        self.assert_record(executor, None, maker="1", taker="1", fees="0.08", profit="-2.08")

    async def test_does_not_wait_for_a_hedge_that_falls_one_quantity_step_short(self):
        """BitMart takes the last price, here 99.9, for what it spends. 99.9 USDT buy only 0.9 ETH at 100."""
        self.set_quantity_step("0.1")

        executor = await self.a_hedge_that_buys("0.9", price="100", exchange="bitmart")

        self.assert_record(executor, None, maker="1", taker="0.9", fees="0.08", profit="-10.08")

    async def test_measures_the_rest_of_a_hedge_by_its_dearest_trade(self):
        """89 of 100 USDT are spent. The rest would buy 0.1 ETH at the average price, but not at 114 or more."""
        self.set_quantity_step("0.1")

        executor = await self.a_hedge_that_buys("0.8", price="97", exchange="gate_io", next_trade=("0.1", "114"))

        self.assert_record(executor, None, maker="1", taker="0.9", fees="0.12", profit="-11.12")

    async def test_waits_if_the_rest_buys_another_quantity_step(self):
        """80 of 100 USDT are spent, and 0.1 ETH costs 10, so a trade is missing."""
        self.set_quantity_step("0.1")
        await self.assert_waits_for_the_last_trade_of_a_hedge(known="0.8", late="0.2", exchange="gate_io")

    async def test_waits_for_the_trades_of_a_hedge_that_has_not_spent_enough(self):
        """40 of 100 USDT are spent, so a trade is missing, also when only its event is left to report it."""
        await self.assert_waits_for_the_last_trade_of_a_hedge(known="0.4", late="0.6", exchange="gate_io")

    async def test_waits_for_the_last_trade_of_a_hedge_with_a_fixed_amount(self):
        """
        Binance is asked for 1 ETH and not for 100 USDT, so the last 0.01 ETH are missing, although 99 USDT are spent.
        The executor ended without them and without their fee.
        """
        await self.assert_waits_for_the_last_trade_of_a_hedge(known="0.99", late="0.01", exchange="binance")

    async def test_waits_for_the_trades_of_a_hedge_that_has_bought_enough_but_not_spent_enough(self):
        """1 ETH was asked for and is there, but it has cost 95 of 100 USDT, so a trade is missing."""
        await self.assert_waits_for_the_last_trade_of_a_hedge(
            known="1", price="95", late="0.05", exchange="gate_io", bought="1.05")

    async def assert_waits_for_the_last_trade_of_a_hedge(self, known, late, exchange, price="100", bought="1"):
        executor = await self.a_hedge_that_buys(known, price=price, exchange=exchange)
        await self.poll(executor, MANY_POLLS)
        self.assert_is_waiting(executor)

        self.fill_from_history("OID-BUY-2", Decimal(late), trade="LATE")
        await self.poll(executor)

        self.assert_record(executor, None, maker="1", taker=bought, fees="0.12", profit="-0.12")

    async def an_open_hedge_that_has_bought_enough(self) -> XEMMExecutor:
        """
        Gate.io takes 100 USDT. 95 of them have bought the 1 ETH that the maker order has sold, and the other 5 can buy
        more. The executor ended with the first trade, so nobody had the second one and its fee.
        """
        self.buy_at("gate_io")
        executor = await self.an_open_maker_order(maker_side=TradeType.SELL)
        await self.complete("OID-SELL-1")
        self.at("gate_io")
        await self.open("OID-BUY-2")
        self.fill("OID-BUY-2", "1", price=Decimal("95"))
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)
        return executor

    async def test_has_all_trades_of_a_hedge_that_buys_more_than_was_asked_for(self):
        executor = await self.an_open_hedge_that_has_bought_enough()
        await self.update("OID-BUY-2", OrderState.FILLED)
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)
        self.fill("OID-BUY-2", "0.05", trade="LATE")
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)  # nobody has said that this was the last one

        self.tracker._cached_orders.clear()
        await self.poll(executor)

        self.assert_record(executor, None, maker="1", taker="1.05", fees="0.12", profit="-0.12")

    async def test_has_what_a_lost_hedge_buys_more_than_was_asked_for(self):
        """It is lost and not failed, so it ends when the connector drops it, with what it has bought by then."""
        executor = await self.an_open_hedge_that_has_bought_enough()
        await self.lose("OID-BUY-2")
        await self.poll(executor, MANY_POLLS)
        self.assert_is_waiting(executor)
        self.fill("OID-BUY-2", "0.05", trade="LATE")
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)

        await self.drop("OID-BUY-2")
        await self.poll(executor)

        self.assertEqual(["OID-SELL-1", "OID-BUY-2"], list(self.placed))
        self.assert_record(executor, None, maker="1", taker="1.05", fees="0.12", profit="-0.12")

    async def test_does_not_wait_for_more_than_a_hedge_without_a_price_could_buy(self):
        """
        The price of the hedge was missing, and the maker order filled before its cancel. The connector finds a price of
        its own, but nobody can say which. The executor waited until the bot stopped.
        """
        executor = await self.a_hedge_that_buys("0.8", price="125", exchange="gate_io", is_price_known=False)

        self.assert_record(executor, None, maker="1", taker="0.8", fees="0.08", profit="-0.08")

    async def test_waits_for_a_trade_of_a_hedge_without_a_price(self):
        """The exchange calls it filled, so there is at least one."""
        executor = await self.a_hedge_that_buys(None, price=None, exchange="gate_io", is_price_known=False)
        await self.poll(executor, MANY_POLLS)
        self.assert_is_waiting(executor)

        self.fill_from_history("OID-BUY-2", Decimal("0.8"), price=Decimal("125"))
        await self.poll(executor)

        self.assert_record(executor, None, maker="1", taker="0.8", fees="0.08", profit="-0.08")

    async def test_has_the_fees_of_two_orders_with_the_same_ids(self):
        """Both exchanges have given the same order ID and the same trade ID. One trade cost 0.04, the other 0.10."""
        self.strategy.buy.side_effect = ["1000"]
        self.strategy.sell.side_effect = ["1000"]
        binance, kucoin = (self.markets[name][0] for name in ("binance", "kucoin"))

        def report_fill(connector, side, fee):
            executor.process_order_filled_event(None, connector, OrderFilledEvent(
                timestamp=1000.0, order_id="1000", trading_pair="ETH-USDT", trade_type=side,
                order_type=OrderType.LIMIT, price=Decimal("100"), amount=Decimal("1"), exchange_trade_id="T",
                trade_fee=AddedToCostTradeFee(flat_fees=[TokenAmount("USDT", Decimal(fee))])))

        executor = self.an_xemm()
        await self.poll(executor)
        report_fill(binance, TradeType.BUY, "0.04")
        executor.process_order_completed_event(None, binance, BuyOrderCompletedEvent(
            timestamp=1000.0, order_id="1000", base_asset="ETH", quote_asset="USDT", base_asset_amount=Decimal("1"),
            quote_asset_amount=Decimal("100"), order_type=OrderType.LIMIT))
        self.assertEqual("1000", executor.taker_order.order_id)
        report_fill(kucoin, TradeType.SELL, "0.10")

        executor.early_stop()

        self.assert_record(executor, CloseType.EARLY_STOP, maker="1", taker="1", fees="0.14", profit="-0.14")

    async def test_does_not_wait_for_what_a_swap_has_not_moved(self):
        """
        A swap through Gateway is one trade. It can move a little less than was asked for, and that is all of it. With
        only one maker order, the profit is what the hedge has brought in less what the maker order has cost, as before.
        """
        self.connect(GatewayBase)
        self.connector.trading_rules = {}
        self.connector.get_quote_price = AsyncMock(return_value=Decimal("100"))
        self.connector.network_transaction_fee = TokenAmount("ETH", Decimal("0.0005"))
        self.tracker.TRADE_FILLS_WAIT_TIMEOUT = 0.01
        self.markets["kucoin"] = (self.connector, self.tracker, self.events)
        self.strategy.connectors = {name: connector for name, (connector, _, _) in self.markets.items()}
        self.make_kucoin_a_swap()
        executor = await self.an_open_maker_order()
        await self.complete("OID-BUY-1")
        self.at("kucoin")
        await self.open("OID-SELL-2")
        await self.update("OID-SELL-2", OrderState.FILLED)
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)

        self.fill("OID-SELL-2", "0.998")
        await self.poll(executor)

        self.assert_record(executor, None, maker="1", taker="0.998", fees="0.08", profit="-0.28")


class TestWhatIsNotKnown(XEMMTestCase):
    async def assert_waits_while(self, lose, find, **config):
        """From the moment something is not known until it is again, the open order is cancelled and none is placed."""
        executor = await self.an_open_maker_order(**config)
        order_id = executor.maker_order.order_id

        lose()
        await self.poll(executor, 3)
        self.strategy.cancel.assert_called_with(executor.maker_connector, executor.maker_trading_pair, order_id)
        self.assertEqual(order_id, executor.maker_order.order_id)
        await self.update(order_id, OrderState.CANCELED)
        await self.poll(executor, MANY_POLLS)

        self.assertEqual([order_id], list(self.placed))
        self.assertEqual((RunnableStatus.RUNNING, 0), (executor.status, executor._current_retries))
        info = executor.get_custom_info()
        self.assertEqual(
            [None] * 3, [info[key] for key in ("trade_profitability", "net_profitability", "maker_target_price")])
        self.assertIn("not known", executor.to_format_status())
        find()
        await self.poll(executor)
        self.assertEqual(2, len(self.placed))
        self.assertIsNotNone(executor.get_custom_info()["maker_target_price"])

    async def test_a_fee_of_the_hedge_whose_rate_was_never_known(self):
        await self.assert_waits_while(
            lose=lambda: self.charge("kucoin", ("SOL", "0.01")), find=lambda: self.set_rate("SOL-ETH", "0.05"))

    async def test_a_fee_of_the_maker_order_whose_rate_was_never_known(self):
        await self.assert_waits_while(
            lose=lambda: self.charge("binance", ("SOL", "0.01")), find=lambda: self.set_rate("SOL-ETH", "0.05"))

    async def test_one_charge_of_several_that_loses_its_rate(self):
        """The others can still be converted, but they are not the cost."""
        self.charge("kucoin", ("USDT", "0.01"), ("BNB", "0.08"))
        self.set_rate("BNB-ETH", "0.005")
        await self.assert_waits_while(
            lose=lambda: self.forget_rate("BNB-ETH"), find=lambda: self.set_rate("BNB-ETH", "0.005"))

    async def test_a_sell_maker_order_without_the_rate_of_a_fee(self):
        self.charge("binance", ("BNB", "0.1"))
        self.set_rate("BNB-ETH", "0.005")
        await self.assert_waits_while(
            lose=lambda: self.forget_rate("BNB-ETH"), find=lambda: self.set_rate("BNB-ETH", "0.005"),
            maker_side=TradeType.SELL)

    async def test_the_rate_between_the_quotes(self):
        self.set_rate("USDC-USDT", "0.9")
        await self.assert_waits_while(
            lose=lambda: self.forget_rate("USDC-USDT"), find=lambda: self.set_rate("USDC-USDT", "0.9"),
            **self.TWO_QUOTES)

    async def test_the_rate_between_the_quotes_for_a_sell_maker_order(self):
        self.set_rate("USDC-USDT", "0.9")
        await self.assert_waits_while(
            lose=lambda: self.forget_rate("USDC-USDT"), find=lambda: self.set_rate("USDC-USDT", "0.9"),
            maker_side=TradeType.SELL, **self.TWO_QUOTES)

    async def test_an_error_of_the_rate_oracle(self):
        self.set_rate("USDC-USDT", "0.9")
        get_pair_rate = MagicMock(side_effect=RuntimeError("the oracle is broken"))

        def break_the_oracle():
            self.oracle.get_pair_rate = get_pair_rate

        def repair_the_oracle():
            get_pair_rate.assert_called_with("USDC-USDT")
            del self.oracle.get_pair_rate

        await self.assert_waits_while(lose=break_the_oracle, find=repair_the_oracle, **self.TWO_QUOTES)

    async def test_the_price_of_the_hedge(self):
        await self.assert_waits_while(
            lose=lambda: self.quote("kucoin", None), find=lambda: self.quote("kucoin", "100"))

    async def test_no_first_order_without_a_price_of_the_hedge(self):
        executor = self.an_xemm()
        for price in (None, "NaN", "0"):
            with self.subTest(price=price):
                self.quote("kucoin", price)
                await self.poll(executor)
                self.assertEqual({}, self.placed)
        self.markets["kucoin"][0].get_quote_price.side_effect = RuntimeError("there is no order book")
        await self.poll(executor)
        self.assertEqual({}, self.placed)
        self.assertIsNone(executor.get_custom_info()["taker_price"])

    async def test_no_first_sell_maker_order_while_no_rate_is_known(self):
        """Without the rate between the quotes, and without that of the fee."""
        self.charge("binance", ("BNB", "0.1"))
        executor = self.an_xemm(maker_side=TradeType.SELL, **self.TWO_QUOTES)
        await self.poll(executor, 3)
        self.set_rate("USDC-USDT", "0.9")
        await self.poll(executor, 3)
        self.assertEqual({}, self.placed)
        self.assertIsNone(executor.get_custom_info()["tx_cost"])

        self.set_rate("BNB-ETH", "0.005")
        await self.poll(executor)

        # 100 USDT are 111.11 USDC, and the order has to earn 1.5 % and what both orders cost.
        self.assertEqual(["OID-SELL-1"], list(self.placed))
        self.assertAlmostEqual(
            Decimal("100") / Decimal("0.9") / Decimal("0.984"), self.sell_order_prices["OID-SELL-1"], places=9)

    async def test_the_maker_price_is_in_the_quote_asset_of_the_maker(self):
        """100 USDC are 90 USDT. The order was placed at the number of USDC, and then judged by that of USDT."""
        self.set_rate("USDC-USDT", "0.9")

        await self.an_open_maker_order(**self.TWO_QUOTES)

        self.assertAlmostEqual(
            Decimal("90") / Decimal("1.016"), self.sell_order_prices["OID-BUY-1"], places=9)

    async def test_a_fee_of_the_maker_order_is_converted_at_the_price_of_its_own_market(self):
        """
        ETH costs 2000 USDT and BTC 50000 USDT, so ETH costs 0.04 BTC, and a fee of 0.0008 BTC is 0.02 ETH. It was
        divided by 2000. The hedge costs 0.0005 ETH, and the order has to earn 1.5 % and both costs.
        """
        self.set_rate("USDT-BTC", "0.00002")
        for maker_side, maker, taker, its_market, share in (
                (TradeType.BUY, "binance", "kucoin", "buying_market", "1.0355"),
                (TradeType.SELL, "kucoin", "binance", "selling_market", "0.9645")):
            with self.subTest(maker_side.name):
                self.placed.clear()
                self.charge(maker, ("BTC", "0.0008"))
                self.charge(taker, ("ETH", "0.0005"))
                self.quote(taker, "2000")
                executor = self.an_xemm(maker_side=maker_side, **{
                    its_market: ConnectorPair(connector_name=maker, trading_pair="ETH-BTC")})

                await self.poll(executor)

                self.assertEqual(Decimal("0.0205"), executor.get_custom_info()["tx_cost"])
                order_id, = self.placed
                self.assertAlmostEqual(Decimal("0.04") / Decimal(share), self.sell_order_prices[order_id], places=9)

    async def test_the_network_fee_of_a_swap(self):
        """A missing rate made it zero, and a fee that was not there yet was an error."""
        self.make_kucoin_a_swap()
        executor = self.an_xemm()
        for fee in (None, TokenAmount("SOL", Decimal("0.01"))):
            with self.subTest(fee=fee):
                self.markets["kucoin"][0].network_transaction_fee = fee
                await self.poll(executor)
                self.assertEqual({}, self.placed)
                self.assertIsNone(executor.get_custom_info()["tx_cost"])

        self.set_rate("ETH-SOL", "20")
        await self.poll(executor)

        self.assert_placed()
        self.assertEqual(Decimal("0.001"), executor.get_custom_info()["tx_cost"])

    async def test_a_token_that_only_starts_with_a_w_is_not_a_wrapped_one(self):
        """The cost was asked for in IF, which has no rate, so it would never be known."""
        executor = self.an_xemm(
            buying_market=ConnectorPair(connector_name="binance", trading_pair="WIF-USDT"),
            selling_market=ConnectorPair(connector_name="kucoin", trading_pair="WIF-USDT"))
        for exchange in self.markets:
            self.charge(exchange, ("WIF", "0.0005"))

        await self.poll(executor)

        self.assert_placed()
        self.assertEqual(Decimal("0.001"), executor.get_custom_info()["tx_cost"])


class TestCancelledMakerOrders(XEMMTestCase):
    async def test_no_replacement_before_the_exchange_has_answered(self):
        executor = await self.an_order_that_is_being_cancelled()
        with patch.object(XEMMExecutor, "logger") as logger:
            await self.poll(executor, 10)
        self.assertTrue(any("has not said yet" in call.args[0] for call in logger.return_value.warning.call_args_list))
        await self.update("OID-BUY-1", OrderState.PENDING_CANCEL)
        self.strategy.cancel.reset_mock()
        self.quote("kucoin", "100")  # too late: the order is being cancelled
        await self.poll(executor, 3)
        self.assert_placed()
        self.strategy.cancel.assert_not_called()

        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)

        self.assert_placed(OID_BUY_2="1")
        self.assertEqual(0, executor._current_retries)
        await self.open("OID-BUY-2")
        await self.poll(executor, 3)
        self.strategy.cancel.assert_not_called()

    async def test_a_completion_after_the_cancel_request_is_hedged_once(self):
        """The cost is still not known then. The hedge does not wait for it. The completion is delivered three times."""
        executor = await self.an_open_maker_order()
        self.charge("kucoin", ("SOL", "0.01"))
        await self.poll(executor)
        self.strategy.cancel.assert_called_once_with("binance", "ETH-USDT", "OID-BUY-1")

        await self.complete("OID-BUY-1")
        self.assert_placed(OID_SELL_2="1")
        self.report_completed("OID-BUY-1", base="1", quote="100")
        await self.poll(executor, 3)
        self.assert_placed(OID_SELL_2="1")
        self.assert_is_waiting(executor)
        self.at("kucoin")
        await self.reject("OID-SELL-2")
        self.assert_placed(OID_SELL_2="1", OID_SELL_3="1")
        self.at("binance")
        self.report_completed("OID-BUY-1", base="1", quote="100")
        await self.poll(executor, 3)
        self.assert_placed(OID_SELL_2="1", OID_SELL_3="1")

        self.at("kucoin")
        await self.complete("OID-SELL-3")
        await self.poll(executor)
        self.assert_record(executor, None, maker="1", taker="1", fees="0.08", profit="-0.08")

    async def test_a_fill_before_the_creation_event_is_found_when_every_message_was_missed(self):
        await self.assert_a_fill_before_the_creation_event_is_kept(is_cancel_reported=False)

    async def test_a_fill_before_the_creation_event_is_found_when_the_cancel_is_reported(self):
        """The tracker keeps the order only for a while after that."""
        await self.assert_a_fill_before_the_creation_event_is_kept(is_cancel_reported=True)

    async def assert_a_fill_before_the_creation_event_is_kept(self, is_cancel_reported):
        executor = self.an_xemm()
        await self.poll(executor)
        self.at("binance")
        self.track("OID-BUY-1")
        self.charge("kucoin", ("SOL", "0.01"))
        await self.poll(executor)
        self.strategy.cancel.assert_called_once_with("binance", "ETH-USDT", "OID-BUY-1")
        executor.unregister_events()
        self.fill("OID-BUY-1", "0.4")
        self.assertIsNone(executor.maker_order.order)
        if is_cancel_reported:
            executor.register_events()
        await self.update("OID-BUY-1", OrderState.CANCELED)
        if is_cancel_reported:
            self.tracker._cached_orders.clear()
        else:
            executor.register_events()
        self.charge("kucoin", ("ETH", "0.0005"))
        await self.poll(executor)
        self.assert_placed(OID_BUY_2="1")

        await self.complete_the_trade(executor, "OID-BUY-2", "OID-SELL-3")

        self.assert_record(executor, CloseType.POSITION_HOLD, maker="1.4", taker="1", fees="0.12", profit="-0.12")

    async def test_a_failure_in_the_last_retry_while_the_price_is_read(self):
        """The limit was only checked before the price was asked for, so a fourth order was placed."""
        executor = self.an_xemm()
        self.at("binance")
        for order_id in ("OID-BUY-1", "OID-BUY-2"):
            await self.poll(executor)
            await self.reject(order_id)
        await self.poll(executor)

        async def quote_price(*_):
            await self.reject("OID-BUY-3")
            return Decimal("100")

        self.markets["kucoin"][0].get_quote_price.side_effect = quote_price
        await self.poll(executor)

        self.assert_placed(OID_BUY_2="1", OID_BUY_3="1")
        self.assert_ended(executor, CloseType.FAILED)

    async def test_a_lost_order_that_fills_after_the_cancel_request_is_hedged(self):
        executor = await self.an_order_that_is_being_cancelled()
        await self.lose("OID-BUY-1")
        self.strategy.cancel.reset_mock()
        await self.poll(executor, MANY_POLLS)
        self.assert_placed()
        self.strategy.cancel.assert_not_called()  # the connector goes on cancelling it by itself

        self.fill("OID-BUY-1", "1")
        await self.poll(executor, 3)

        self.assert_placed(OID_SELL_2="1")
        self.at("kucoin")
        await self.complete("OID-SELL-2")
        await self.poll(executor)
        self.assert_record(executor, None, maker="1", taker="1", fees="0.08", profit="-0.08")

    async def test_a_lost_order_that_is_nearly_filled_is_only_hedged_once_it_is_complete(self):
        """The tracker reports it as completed when it loses it. Five quantity steps are missing, and can still fill."""
        executor = await self.an_open_maker_order(order_amount=Decimal("1000000"))
        self.fill("OID-BUY-1", "999999.9995")
        completed = MagicMock()
        listener = EventForwarder(completed)
        self.events.add_listener(MarketEvent.BuyOrderCompleted, listener)
        await self.lose("OID-BUY-1")
        completed.assert_called_once()

        await self.poll(executor, MANY_POLLS)
        self.assertEqual(["OID-BUY-1"], list(self.placed))
        self.assertEqual(RunnableStatus.RUNNING, executor.status)

        self.fill("OID-BUY-1", "0.0005", trade="LAST")
        await self.poll(executor, 3)
        self.assertEqual({"OID-BUY-1": Decimal("1000000"), "OID-SELL-2": Decimal("1000000")}, self.placed)

    async def test_a_lost_order_is_neither_cancelled_nor_replaced_while_a_cost_is_not_known(self):
        executor = await self.an_open_maker_order()
        await self.lose("OID-BUY-1")
        self.charge("kucoin", ("SOL", "0.01"))

        await self.poll(executor, MANY_POLLS)

        self.assert_placed()
        self.assertEqual("OID-BUY-1", executor.maker_order.order_id)
        self.strategy.cancel.assert_not_called()


class TestPositionsOfAnXEMM(OtherExecutorsAccountingTestCase):
    """What the orchestrator reports and saves of it."""

    async def test_have_what_a_failed_maker_order_had_filled(self):
        executor = await self.an_xemm()
        self.fill("OID-BUY-1", "0.4")
        await self.update("OID-BUY-1", OrderState.FAILED)
        await self.poll(executor)
        await self.complete("OID-BUY-2")
        self.at("kucoin")
        await self.complete("OID-SELL-3")

        await self.poll(executor)

        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        for _ in range(2):
            self.assert_positions(("binance", TradeType.BUY, "1.4"), ("kucoin", TradeType.SELL, "1"))
            self.assert_counted(volume="240", fees="0.12", profit="-0.12")
            await self.restart()

    async def a_held_xemm_with_a_fee_in_sol(self) -> XEMMExecutor:
        """The first maker order has failed. Its fill has cost 0.01 SOL, and the other two fills 0.04 USDT each."""
        executor = await self.an_xemm()
        ExecutorOnAConnectorTestCase.fill(
            self, "OID-BUY-1", Decimal("0.4"), flat_fees=[TokenAmount("SOL", Decimal("0.01"))])
        await self.update("OID-BUY-1", OrderState.FAILED)
        await self.poll(executor)
        await self.complete("OID-BUY-2")
        self.at("kucoin")
        await self.complete("OID-SELL-3")
        await self.poll(executor)
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        return executor

    def assert_fees(self, executor, fees, is_every_fee_known=True):
        """The positions and the record of the executor have the same ones."""
        self.assert_counted(volume="240", fees=fees, profit=f"-{fees}")
        info = executor.executor_info
        self.assertEqual((Decimal(fees), Decimal(f"-{fees}")), (info.cum_fees_quote, info.net_pnl_quote))
        self.assertEqual(Decimal(fees) if is_every_fee_known else None, info.custom_info["cum_fees_quote"])

    async def test_have_the_same_fees_as_the_final_record_when_a_rate_changes(self):
        """
        A SOL costs 100 USDT from the fill to the first report, so it does not matter which of them converts the fee.
        It costs 110 later. The record then had 1.10 for a fee of 1.
        """
        with self.a_rate("100"):
            executor = await self.a_held_xemm_with_a_fee_in_sol()
            self.assert_fees(executor, "1.08")
        with self.a_rate("110"):
            self.assert_fees(executor, "1.08")

    async def test_a_fee_that_was_not_known_stays_so_in_the_final_record(self):
        """The positions have it as not known for good, so a rate that is found later must not change the record."""
        with patch.object(TradeFeeBase, "_get_exchange_rate", side_effect=ValueError("there is no rate")):
            executor = await self.a_held_xemm_with_a_fee_in_sol()
            self.assert_fees(executor, "0.08", is_every_fee_known=False)
        with self.a_rate("110"):
            self.assert_fees(executor, "0.08", is_every_fee_known=False)

    async def test_have_what_a_cancelled_maker_order_had_filled_when_the_bot_stops(self):
        """Nobody knew the order any more once XEMM had asked to cancel it."""
        executor = await self.an_xemm()
        self.fill("OID-BUY-1", "0.4")
        await self.poll(executor)  # the order costs as much as the hedge brings in
        self.strategy.cancel.assert_called_once_with("binance", "ETH-USDT", "OID-BUY-1")
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        self.assertEqual("OID-BUY-2", executor.maker_order.order_id)

        with patch("hummingbot.strategy_v2.executors.executor_orchestrator.asyncio.sleep", new=AsyncMock()):
            await self.orchestrator.stop()
        self.orchestrator = ExecutorOrchestrator(strategy=self.strategy)

        self.assert_positions(("binance", TradeType.BUY, "0.4"))
        self.assert_counted(volume="40", fees="0.04", profit="-0.04")
