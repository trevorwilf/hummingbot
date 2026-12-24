"""Test that MEXC fill recreation uses schema-aware fee types."""
import unittest
import inspect
from decimal import Decimal
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from unittest.mock import AsyncMock, patch

from bidict import bidict

from hummingbot.connector.exchange.mexc.mexc_exchange import MexcExchange
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.trade_fee import (
    AddedToCostTradeFee,
    DeductedFromReturnsTradeFee,
    TokenAmount,
    TradeFeeSchema,
)
from hummingbot.core.event.event_logger import EventLogger
from hummingbot.core.event.events import MarketEvent


class TestMexcFillRecreationFee(unittest.TestCase):

    def test_no_hardcoded_deducted_from_returns_in_fill_recreation(self):
        """The fill-recreation path must not hardcode DeductedFromReturnsTradeFee."""
        from hummingbot.connector.exchange.mexc.mexc_exchange import MexcExchange
        source = inspect.getsource(MexcExchange)
        lines = source.split('\n')
        in_fill_recreation = False
        for line in lines:
            if 'Recreating missing trade in TradeFill' in line:
                in_fill_recreation = True
            if in_fill_recreation:
                break
            if 'trade_fee=DeductedFromReturnsTradeFee(' in line:
                self.fail(
                    "Found hardcoded DeductedFromReturnsTradeFee in fill recreation path. "
                    "Should use TradeFeeBase.new_spot_fee() instead."
                )

    def test_fill_recreation_uses_new_spot_fee(self):
        """The fill-recreation path should use TradeFeeBase.new_spot_fee."""
        from hummingbot.connector.exchange.mexc.mexc_exchange import MexcExchange
        source = inspect.getsource(MexcExchange._update_order_fills_from_trades)
        self.assertIn("new_spot_fee", source,
                      "Fill recreation should use TradeFeeBase.new_spot_fee()")


class TestMexcRebuiltFillCarriesItsFee(IsolatedAsyncioWrapperTestCase):
    """After a restart the connector knows an order only from the database. A fill of that order
    in the trade history is rebuilt as a fill event, which must carry the fee the exchange charged."""

    def setUp(self):
        super().setUp()
        self.exchange = MexcExchange(
            mexc_api_key="test",
            mexc_api_secret="test",
            trading_pairs=["BTC-USDT"],
            trading_required=False,
        )
        self.exchange._set_trading_pair_symbol_map(bidict({"BTCUSDT": "BTC-USDT"}))
        self.exchange._set_current_timestamp(1700000100)
        self.exchange.add_exchange_order_ids_from_market_recorder({"99999": "OID99"})
        self.fill_logger = EventLogger()
        self.exchange.add_listener(MarketEvent.OrderFilled, self.fill_logger)

    async def _rebuild_fill(self, **trade_fields):
        trade = {
            "symbol": "BTCUSDT",
            "id": "30000",
            "orderId": "99999",
            "price": "50000",
            "qty": "0.1",
            "quoteQty": "5000",
            "time": 1700000000000,
            "isMaker": True,
            **trade_fields,
        }
        self.assertEqual({}, self.exchange.in_flight_orders)
        with patch.object(self.exchange, "_api_get", new_callable=AsyncMock, return_value=[trade]):
            await self.exchange._update_order_fills_from_trades()
        self.assertEqual(1, len(self.fill_logger.event_log))
        fill = self.fill_logger.event_log[0]
        self.assertEqual("OID99", fill.order_id)
        self.assertEqual("30000", fill.exchange_trade_id)
        self.assertEqual(1700000000, fill.timestamp)
        # The commission is the whole fee: a percentage on top of it would be charged as well.
        self.assertEqual(Decimal("0"), fill.trade_fee.percent)
        return fill

    async def test_buy_fee_is_added_to_the_cost(self):
        fill = await self._rebuild_fill(isBuyer=True, commission="2.5", commissionAsset="USDT")

        self.assertEqual(TradeType.BUY, fill.trade_type)
        self.assertIsInstance(fill.trade_fee, AddedToCostTradeFee)
        self.assertEqual([TokenAmount("USDT", Decimal("2.5"))], fill.trade_fee.flat_fees)
        self.assertEqual(
            Decimal("2.5"), fill.trade_fee.fee_amount_in_token("BTC-USDT", fill.price, fill.amount, "USDT"))

    async def test_buy_fee_follows_the_configured_fee_schema(self):
        # Set on this connector only: the schema loader writes an override into the shared default.
        self.exchange._trade_fee_schema = TradeFeeSchema(buy_percent_fee_deducted_from_returns=True)

        fill = await self._rebuild_fill(isBuyer=True, commission="0.00005", commissionAsset="BTC")

        self.assertEqual(TradeType.BUY, fill.trade_type)
        self.assertIsInstance(fill.trade_fee, DeductedFromReturnsTradeFee)
        self.assertEqual([TokenAmount("BTC", Decimal("0.00005"))], fill.trade_fee.flat_fees)

    async def test_sell_fee_in_a_third_asset_is_deducted_from_the_returns(self):
        fill = await self._rebuild_fill(isBuyer=False, commission="0.75", commissionAsset="MX")

        self.assertEqual(TradeType.SELL, fill.trade_type)
        self.assertIsInstance(fill.trade_fee, DeductedFromReturnsTradeFee)
        self.assertEqual([TokenAmount("MX", Decimal("0.75"))], fill.trade_fee.flat_fees)


if __name__ == "__main__":
    unittest.main()
