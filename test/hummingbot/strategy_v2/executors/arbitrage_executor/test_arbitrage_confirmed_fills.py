"""Arbitrage keeps an order that the exchange calls filled until it knows the trades of it.

An exchange can confirm that an order has filled before it reports the trades. The tracker waits a few seconds for them
and then goes on without them. The order had filled nothing then, as far as the executor could see: it could end as
FAILED with a purchase nobody recorded, or as COMPLETED without the amounts and the fees.

The executor has two real order trackers and real events, only the exchanges are missing. Each fill costs 0.04 USDT.
"""
import json
from decimal import Decimal
from test.hummingbot.strategy_v2.executors.order_executor.test_terminal_exposure import (
    MANY_POLLS,
    ExecutorOnAConnectorTestCase,
)
from test.hummingbot.strategy_v2.executors.test_retry_limit_and_fills import TwoMarketsTestCase
from test.hummingbot.strategy_v2.executors.test_seeded_and_stored_positions import OtherExecutorsAccountingTestCase
from unittest.mock import AsyncMock, MagicMock, patch

from hummingbot.connector.gateway.gateway_base import GatewayBase
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount
from hummingbot.core.event.events import OrderFilledEvent
from hummingbot.core.rate_oracle.rate_oracle import RateOracle
from hummingbot.strategy_v2.executors.arbitrage_executor.arbitrage_executor import ArbitrageExecutor
from hummingbot.strategy_v2.executors.arbitrage_executor.data_types import ArbitrageExecutorConfig
from hummingbot.strategy_v2.executors.data_types import ConnectorPair
from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator
from hummingbot.strategy_v2.models.executors import CloseType


class TestConfirmedFills(TwoMarketsTestCase):
    """Buys 1 ETH on Binance and sells it on KuCoin. Two retries are allowed."""

    def an_arbitrage_executor(self) -> ArbitrageExecutor:
        for _, tracker, _ in self.markets.values():
            tracker.TRADE_FILLS_WAIT_TIMEOUT = 0.01
        return self.running(ArbitrageExecutor(self.strategy, ArbitrageExecutorConfig(
            id="test-arbitrage", timestamp=1000.0, order_amount=Decimal("1"), min_profitability=Decimal("0.01"),
            **self.pairs), update_interval=0, max_retries=2))

    async def an_arbitrage(self) -> ArbitrageExecutor:
        executor = self.an_arbitrage_executor()
        await executor.execute_arbitrage()
        self.assertEqual(["OID-BUY-1", "OID-SELL-2"], list(self.placed))
        return executor

    async def confirm(self, exchange, order_id):
        """The exchange calls the order filled, and reports no trade."""
        self.at(exchange)
        await self.open(order_id)
        await self.update(order_id, OrderState.FILLED)

    async def a_purchase_without_a_sale(self) -> ArbitrageExecutor:
        """The purchase is confirmed, and every sale is rejected."""
        executor = await self.an_arbitrage()
        await self.confirm("binance", "OID-BUY-1")
        self.at("kucoin")
        for order_id in ("OID-SELL-2", "OID-SELL-3", "OID-SELL-4"):
            await self.reject(order_id)
        await self.poll(executor, MANY_POLLS)
        self.assertEqual(["OID-BUY-1", "OID-SELL-2", "OID-SELL-3", "OID-SELL-4"], list(self.placed))
        self.assert_is_waiting(executor)
        self.assertIsNone(executor.close_type)
        self.at("binance")
        return executor

    async def assert_has_the_purchase(self, executor):
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)
        self.assertEqual(Decimal("1"), executor._executed_amount(*executor._legs[0]))
        self.assertEqual(Decimal("0.04"), executor.cum_fees_quote)

    async def test_a_confirmed_purchase_is_not_a_failure(self):
        executor = await self.a_purchase_without_a_sale()
        self.fill("OID-BUY-1", "1")
        await self.assert_has_the_purchase(executor)

    async def test_a_confirmed_purchase_whose_trade_only_an_event_reports(self):
        """The tracker does not have the order any more by then."""
        executor = await self.a_purchase_without_a_sale()
        self.tracker._cached_orders.clear()
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)
        self.fill_from_history("OID-BUY-1", Decimal("1"))
        await self.assert_has_the_purchase(executor)

    async def test_the_final_record_has_the_trades_of_both_legs(self):
        executor = await self.an_arbitrage()
        await self.confirm("binance", "OID-BUY-1")
        await self.confirm("kucoin", "OID-SELL-2")
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)
        self.fill("OID-SELL-2", "0.4")
        self.at("binance")
        self.fill("OID-BUY-1", "1", price=Decimal("99"))
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)
        self.assertNotIn("buy_filled_base", executor.get_custom_info())

        self.at("kucoin")
        self.fill("OID-SELL-2", "0.6", trade="LATE")
        await self.poll(executor)

        self.assert_ended(executor, CloseType.COMPLETED)
        self.assertEqual((Decimal("0.12"), Decimal("0.88")), (executor.cum_fees_quote, executor.net_pnl_quote))
        self.assert_recorded(executor, bought=("1", "99"), sold=("1", "100"), fees="0.12")

    def assert_recorded(self, executor, bought, sold, fees):
        """What each leg has traded, in ETH and in USDT, as the recorder writes it to the database."""
        record = json.loads(executor.executor_info.model_dump_json())["custom_info"]
        for leg, amounts in (("buy", bought), ("sell", sold)):
            self.assertEqual([Decimal(amount) for amount in amounts],
                             [Decimal(record[f"{leg}_filled_{asset}"]) for asset in ("base", "quote")])
        self.assertEqual(Decimal(bought[0]) - Decimal(sold[0]), Decimal(record["open_base"]))
        self.assertEqual(fees, record["cum_fees_quote"])

    async def test_a_charge_without_a_rate_hides_no_other_fee(self):
        """Nobody knows what the 0.01 SOL are worth. That hid the 0.04 USDT. The record says that a part is missing."""
        self.start_patch(patch.object(RateOracle, "_shared_instance", RateOracle(source=MagicMock())))
        executor = await self.an_arbitrage()
        self.at("binance")
        await self.open("OID-BUY-1")
        ExecutorOnAConnectorTestCase.fill(self, "OID-BUY-1", Decimal("1"), flat_fees=[
            TokenAmount("SOL", Decimal("0.01")), TokenAmount("USDT", Decimal("0.04"))])
        await self.update("OID-BUY-1", OrderState.FILLED)
        self.at("kucoin")
        await self.complete("OID-SELL-2")

        await self.poll(executor)

        self.assert_ended(executor, CloseType.COMPLETED)
        self.assertEqual((Decimal("0.08"), Decimal("-0.08")), (executor.cum_fees_quote, executor.net_pnl_quote))
        self.assert_recorded(executor, bought=("1", "100"), sold=("1", "100"), fees=None)

    async def test_a_later_rate_does_not_change_a_fee(self):
        """
        The purchase costs 0.01 SOL. Every report converted it again, so the profit of a closed trade changed. A SOL
        costs 100 USDT from the fill to the first report, so it does not matter which of them converts the fee.
        """
        executor = await self.an_arbitrage()
        with self.a_rate("100"):
            self.at("binance")
            await self.open("OID-BUY-1")
            ExecutorOnAConnectorTestCase.fill(
                self, "OID-BUY-1", Decimal("1"), flat_fees=[TokenAmount("SOL", Decimal("0.01"))])
            await self.update("OID-BUY-1", OrderState.FILLED)
            self.at("kucoin")
            await self.complete("OID-SELL-2")
            await self.poll(executor)
            self.assert_ended(executor, CloseType.COMPLETED)
            self.assert_fees(executor, "1.04")

        with self.a_rate("110"):
            self.assert_fees(executor, "1.04")

    def assert_fees(self, executor, fees):
        self.assertEqual((Decimal(fees), Decimal(f"-{fees}")), (executor.cum_fees_quote, executor.net_pnl_quote))
        self.assertEqual(Decimal(fees), executor.get_custom_info()["cum_fees_quote"])

    async def test_two_orders_with_the_same_ids_have_a_fee_each(self):
        """Both exchanges have given the same order ID and the same trade ID. One trade cost 0.04, the other 0.10."""
        self.strategy.buy.side_effect = ["1000"]
        self.strategy.sell.side_effect = ["1000"]
        executor = self.an_arbitrage_executor()
        await executor.execute_arbitrage()

        for exchange, side, fee in (("binance", TradeType.BUY, "0.04"), ("kucoin", TradeType.SELL, "0.10")):
            executor.process_order_filled_event(None, self.markets[exchange][0], OrderFilledEvent(
                timestamp=1000.0, order_id="1000", trading_pair="ETH-USDT", trade_type=side,
                order_type=OrderType.MARKET, price=Decimal("100"), amount=Decimal("1"), exchange_trade_id="T",
                trade_fee=AddedToCostTradeFee(flat_fees=[TokenAmount("USDT", Decimal(fee))])))

        self.assertEqual(Decimal("0.14"), executor.cum_fees_quote)

    async def an_open_purchase(self, amount, price, exchange) -> ArbitrageExecutor:
        """The sale is complete. The purchase is open on this exchange, and this trade of it is known."""
        self.markets[exchange] = self.markets.pop("binance")
        self.strategy.connectors = {name: connector for name, (connector, _, _) in self.markets.items()}
        self.pairs["buying_market"] = ConnectorPair(connector_name=exchange, trading_pair="ETH-USDT")
        executor = await self.an_arbitrage()
        self.at("kucoin")
        await self.complete("OID-SELL-2")
        self.at(exchange)
        self.sell_order_types["OID-BUY-1"] = OrderType.MARKET  # the tracker gets the type from here
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", amount, price=Decimal(price))
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)
        return executor

    async def a_purchase_the_connector_does_not_follow_any_more(
            self, amount, price, exchange) -> ArbitrageExecutor:
        """This exchange calls the purchase filled, and this trade of it is known."""
        executor = await self.an_open_purchase(amount, price, exchange)
        await self.update("OID-BUY-1", OrderState.FILLED)
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)  # as long as the connector follows the order, another trade can come

        self.tracker._cached_orders.clear()
        await self.poll(executor, 3)
        return executor

    async def test_a_purchase_that_buys_more_than_was_asked_for_has_all_its_trades(self):
        """
        Gate.io takes 100 USDT. 95 of them buy the 1 ETH that was asked for, and the other 5 buy more. The executor
        ended with the first trade, so nobody had the second one and its fee.
        """
        executor = await self.an_open_purchase("1", price="95", exchange="gate_io")
        await self.update("OID-BUY-1", OrderState.FILLED)
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)
        self.fill("OID-BUY-1", "0.05", trade="LATE")
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)  # nobody has said that this was the last one

        self.tracker._cached_orders.clear()
        await self.poll(executor)

        self.assert_ended(executor, CloseType.COMPLETED)
        self.assert_recorded(executor, bought=("1.05", "100"), sold=("1", "100"), fees="0.12")

    async def test_a_lost_purchase_that_has_bought_what_was_asked_for_can_still_buy_more(self):
        """It is lost and not failed, so it ends when the connector drops it, with what it has bought by then."""
        executor = await self.an_open_purchase("1", price="95", exchange="gate_io")
        await self.lose("OID-BUY-1")
        await self.poll(executor, MANY_POLLS)
        self.assert_is_waiting(executor)
        self.fill("OID-BUY-1", "0.02", trade="LATE")
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)

        await self.drop("OID-BUY-1")
        await self.poll(executor)

        self.assertEqual(["OID-BUY-1", "OID-SELL-2"], list(self.placed))
        self.assert_ended(executor, CloseType.COMPLETED)
        self.assert_recorded(executor, bought=("1.02", "97"), sold=("1", "100"), fees="0.12")

    async def test_a_purchase_that_could_not_buy_more_completes_its_leg(self):
        """Gate.io takes a market order that buys as an amount of USDT. At 125, 100 USDT buy 0.8 ETH."""
        executor = await self.a_purchase_the_connector_does_not_follow_any_more("0.8", price="125", exchange="gate_io")

        self.assert_ended(executor, CloseType.COMPLETED)
        self.assert_recorded(executor, bought=("0.8", "100"), sold=("1", "100"), fees="0.08")

    async def test_a_purchase_of_a_fixed_amount_that_fell_short_is_held(self):
        """
        Binance is asked for 1 ETH and calls the order filled, but only 0.99 are known when the connector lets go of it.
        A trade was not reported, or the exchange has ended the order early. The executor cannot tell, so it does not
        say that the trade is complete: each market gets a position with what is known.
        """
        executor = await self.a_purchase_the_connector_does_not_follow_any_more("0.99", price="100", exchange="binance")

        self.assert_ended(executor, CloseType.POSITION_HOLD)
        self.assert_recorded(executor, bought=("0.99", "99"), sold=("1", "100"), fees="0.08")

    async def test_a_sale_that_the_exchange_has_ended_early_is_held(self):
        """Gate.io calls a market order filled that has found bids for only 0.8 of 1 ETH. No more trades will come."""
        executor = await self.an_arbitrage()
        self.at("binance")
        await self.complete("OID-BUY-1")
        self.at("kucoin")
        await self.open("OID-SELL-2")
        self.fill("OID-SELL-2", "0.8")
        await self.update("OID-SELL-2", OrderState.FILLED)
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)  # as long as the connector follows the order, another trade can come

        self.tracker._cached_orders.clear()
        await self.poll(executor)

        self.assertEqual(["OID-BUY-1", "OID-SELL-2"], list(self.placed))
        self.assert_ended(executor, CloseType.POSITION_HOLD)
        self.assert_recorded(executor, bought=("1", "100"), sold=("0.8", "80"), fees="0.08")

    async def test_a_late_fill_of_a_replaced_sale_is_held(self):
        """0.4 ETH of a sale that has failed are reported after its replacement for 1 ETH was placed. So 1.4 are sold."""
        executor = await self.an_arbitrage()
        self.at("binance")
        await self.complete("OID-BUY-1")
        self.at("kucoin")
        await self.open("OID-SELL-2")
        await self.update("OID-SELL-2", OrderState.FAILED)
        await self.poll(executor)
        self.fill_from_history("OID-SELL-2", Decimal("0.4"))
        await self.complete("OID-SELL-3")
        await self.poll(executor)

        self.assert_ended(executor, CloseType.POSITION_HOLD)
        self.assert_recorded(executor, bought=("1", "100"), sold=("1.4", "140"), fees="0.12")

    async def test_places_nothing_if_it_is_stopped_while_the_prices_are_read(self):
        """The kill switch arrives in between. The executor sent both orders all the same, and listened to neither."""
        for stop in ("early_stop", "pause"):
            with self.subTest(stop):
                executor = self.an_arbitrage_executor()

                async def stop_it():
                    executor._trade_pnl_pct = Decimal("0.5")
                    if stop == "early_stop":
                        executor.early_stop()
                    else:
                        executor.is_paused = True

                executor.update_trade_pnl_pct, executor.update_tx_cost = stop_it, AsyncMock()
                executor._last_tx_cost = Decimal("0")

                await executor.control_task()

                self.assertEqual({}, self.placed)

    async def test_a_stop_after_the_end_changes_nothing(self):
        """The kill switch also stops the executors that have ended a short time ago. That took their profit away."""
        executor = await self.an_arbitrage()
        self.at("binance")
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "1", price=Decimal("99"))
        await self.update("OID-BUY-1", OrderState.FILLED)
        self.at("kucoin")
        await self.complete("OID-SELL-2")
        await self.poll(executor)

        executor.early_stop()

        self.assert_ended(executor, CloseType.COMPLETED)
        self.assertEqual(Decimal("0.92"), executor.net_pnl_quote)

    async def test_a_dropped_purchase_that_an_answer_calls_filled_is_bought_again(self):
        """The answer was under way when the connector dropped the order. Only what is known to have filled counts."""
        executor = await self.an_open_purchase("0.4", price="100", exchange="binance")
        order = self.tracker.fetch_order("OID-BUY-1")
        await self.lose("OID-BUY-1")
        await self.drop("OID-BUY-1")
        order.current_state = OrderState.FILLED
        await self.poll(executor)

        self.assertEqual({"OID-BUY-1": Decimal("1"), "OID-SELL-2": Decimal("1"), "OID-BUY-3": Decimal("0.6")}, self.placed)
        self.assert_is_waiting(executor)

    async def test_a_swap_that_moves_a_little_less_completes_its_leg(self):
        """A swap through Gateway is one trade, so nothing more of it will be reported."""
        self.connect(GatewayBase)
        self.connector.trading_rules = {}
        self.markets["kucoin"] = (self.connector, self.tracker, self.events)
        self.strategy.connectors = {name: connector for name, (connector, _, _) in self.markets.items()}
        executor = await self.an_arbitrage()
        self.at("binance")
        await self.complete("OID-BUY-1")
        await self.confirm("kucoin", "OID-SELL-2")
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)

        self.fill("OID-SELL-2", "0.998")
        await self.poll(executor)

        self.assert_ended(executor, CloseType.COMPLETED)
        self.assertEqual(Decimal("0.08"), executor.cum_fees_quote)


class TestPositionOfAConfirmedPurchase(OtherExecutorsAccountingTestCase):
    async def test_is_saved_when_the_bot_stops(self):
        """The executor had ended as FAILED before the trade was reported, so no position had it."""
        executor = await self.an_arbitrage()
        self.at("binance")
        self.tracker.TRADE_FILLS_WAIT_TIMEOUT = 0.01
        await self.update("OID-BUY-1", OrderState.FILLED)
        self.at("kucoin")
        await self.update("OID-SELL-2", OrderState.FAILED)
        for order_id in ("OID-SELL-3", "OID-SELL-4"):
            await self.reject(order_id)
        await self.poll(executor, 3)
        self.at("binance")
        self.fill("OID-BUY-1", "1")

        with patch("hummingbot.strategy_v2.executors.executor_orchestrator.asyncio.sleep", new=AsyncMock()):
            await self.orchestrator.stop()
        self.orchestrator = ExecutorOrchestrator(strategy=self.strategy)

        self.assert_positions(("binance", TradeType.BUY, "1"))
        self.assert_counted(volume="100", fees="0.04", profit="-0.04")
