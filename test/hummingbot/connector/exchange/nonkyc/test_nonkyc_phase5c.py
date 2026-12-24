"""Phase 5C: Dynamic Fee System unit tests."""
import asyncio
from decimal import Decimal
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from unittest.mock import AsyncMock, patch

from hummingbot.connector.exchange.nonkyc.nonkyc_exchange import NonkycExchange
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.trade_fee import DeductedFromReturnsTradeFee


class TestPhase5CDynamicFees(IsolatedAsyncioWrapperTestCase):

    def setUp(self):
        super().setUp()
        self.exchange = NonkycExchange(
            nonkyc_api_key="test",
            nonkyc_api_secret="test",
            trading_pairs=["BTC-USDT"],
            trading_required=False,
        )

    def test_trading_fees_dict_initialized_empty(self):
        """Phase 5C: _trading_fees should be an empty dict on init."""
        self.assertIsInstance(self.exchange._trading_fees, dict)
        self.assertEqual(0, len(self.exchange._trading_fees))

    def test_get_fee_falls_back_to_defaults_when_no_computed_rates(self):
        """Phase 5C: _get_fee should use static defaults when _trading_fees is empty."""
        fee = self.exchange._get_fee("BTC", "USDT", OrderType.LIMIT, TradeType.BUY, Decimal("1"))
        from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
        self.assertIsInstance(fee, AddedToCostTradeFee)
        # Should match the DEFAULT_FEES maker rate
        self.assertGreater(fee.percent, Decimal("0"))

    def test_get_fee_uses_computed_maker_rate(self):
        """Phase 5C: _get_fee should return computed maker rate when is_maker=True."""
        self.exchange._trading_fees = {
            "maker_fee": Decimal("0.002"),
            "taker_fee": Decimal("0.003"),
        }
        fee = self.exchange._get_fee(
            "BTC", "USDT", OrderType.LIMIT, TradeType.BUY, Decimal("1"),
            is_maker=True)
        self.assertEqual(Decimal("0.002"), fee.percent)

    def test_get_fee_uses_computed_taker_rate(self):
        """Phase 5C: _get_fee should return computed taker rate for non-maker orders."""
        self.exchange._trading_fees = {
            "maker_fee": Decimal("0.002"),
            "taker_fee": Decimal("0.003"),
        }
        fee = self.exchange._get_fee(
            "BTC", "USDT", OrderType.LIMIT, TradeType.BUY, Decimal("1"))
        self.assertEqual(Decimal("0.003"), fee.percent)

    def test_get_fee_respects_explicit_is_maker_flag(self):
        """Phase 5C: _get_fee should respect explicit is_maker=True even for LIMIT orders."""
        self.exchange._trading_fees = {
            "maker_fee": Decimal("0.001"),
            "taker_fee": Decimal("0.005"),
        }
        fee = self.exchange._get_fee(
            "BTC", "USDT", OrderType.LIMIT, TradeType.BUY, Decimal("1"),
            is_maker=True)
        self.assertEqual(Decimal("0.001"), fee.percent)

    def test_get_fee_partial_cache_falls_back(self):
        """Phase 5C: If only taker is cached, maker should fall back to defaults."""
        self.exchange._trading_fees = {"taker_fee": Decimal("0.003")}
        fee = self.exchange._get_fee(
            "BTC", "USDT", OrderType.LIMIT, TradeType.BUY, Decimal("1"),
            is_maker=True)
        # maker_fee not in cache -> should fall back to estimate_fee_pct
        # The fee should be the static default, not the taker rate
        self.assertNotEqual(Decimal("0.003"), fee.percent)

    async def test_update_trading_fees_computes_from_trades(self):
        """HB-5.2c: the rates are no longer computed from trades. GET /tradingfees names them, in percent."""
        with patch.object(self.exchange, '_api_get', new_callable=AsyncMock,
                          return_value={"makerFee": 0.2, "takerFee": 0.3}) as api_get:
            await self.exchange._update_trading_fees()

        api_get.assert_awaited_once_with(path_url="/tradingfees", is_auth_required=True)
        self.assertEqual(
            {"maker_fee": Decimal("0.002"), "taker_fee": Decimal("0.003")}, self.exchange._trading_fees)

    async def test_update_trading_fees_skips_zero_fee_trades(self):
        """HB-5.2c: there are no trades to skip. A rate of zero is one that the exchange names, so it is used."""
        with patch.object(self.exchange, '_api_get', new_callable=AsyncMock,
                          return_value={"makerFee": 0, "takerFee": 0.1}):
            await self.exchange._update_trading_fees()

        self.assertEqual({"maker_fee": Decimal("0"), "taker_fee": Decimal("0.001")}, self.exchange._trading_fees)
        fee = self.exchange._get_fee(
            "BTC", "USDT", OrderType.LIMIT, TradeType.BUY, Decimal("1"), is_maker=True)
        self.assertEqual(Decimal("0"), fee.percent)

    async def test_update_trading_fees_empty_history_keeps_empty_cache(self):
        """Phase 5C: an empty answer should not populate _trading_fees. HB-5.2c: it is the one of /tradingfees now."""
        for answer in ([], {}, None, ""):
            with self.subTest(answer=answer):
                with patch.object(self.exchange, '_api_get', new_callable=AsyncMock, return_value=answer):
                    await self.exchange._update_trading_fees()

                self.assertEqual(0, len(self.exchange._trading_fees))

    async def test_update_trading_fees_handles_api_error_gracefully(self):
        """Phase 5C: API errors should be caught without crashing."""
        with patch.object(self.exchange, '_api_get', new_callable=AsyncMock,
                          side_effect=Exception("Connection error")):
            # Should not raise
            await self.exchange._update_trading_fees()

        self.assertEqual(0, len(self.exchange._trading_fees))

    async def test_update_trading_fees_averages_multiple_trades(self):
        """HB-5.2c: nothing is averaged, the next answer replaces the rates. They can also come as text."""
        for answer, maker_fee, taker_fee in (
                ({"makerFee": 0.2, "takerFee": 0.4}, "0.002", "0.004"),
                ({"makerFee": "0.15", "takerFee": "0.25"}, "0.0015", "0.0025")):
            self.exchange._trading_fees_last_computed = 0
            with patch.object(self.exchange, '_api_get', new_callable=AsyncMock, return_value=answer):
                await self.exchange._update_trading_fees()

            self.assertEqual(
                {"maker_fee": Decimal(maker_fee), "taker_fee": Decimal(taker_fee)}, self.exchange._trading_fees)

    async def test_update_trading_fees_skips_alternate_fee_asset_trades(self):
        """HB-5.2c: the asset of a fee plays no part any more. Rates that cannot be right leave _trading_fees empty."""
        self.exchange._trading_fees_last_computed = 0
        for rate in (None, "", "abc", "NaN", True, [], -0.1, 100, "Infinity"):
            with self.subTest(rate=rate):
                with patch.object(self.exchange, '_api_get', new_callable=AsyncMock,
                                  return_value={"makerFee": rate, "takerFee": rate}):
                    await self.exchange._update_trading_fees()

                self.assertNotIn("maker_fee", self.exchange._trading_fees)
                self.assertNotIn("taker_fee", self.exchange._trading_fees)

    async def test_update_trading_fees_mixed_normal_and_alternate_trades(self):
        """HB-5.2c: an answer with one good rate is not used in part."""
        self.exchange._trading_fees_last_computed = 0
        for answer in ({"makerFee": 0.2}, {"takerFee": 0.2}, {"makerFee": 0.2, "takerFee": None},
                       {"makerFee": "abc", "takerFee": 0.2}):
            with self.subTest(answer=answer):
                with patch.object(self.exchange, '_api_get', new_callable=AsyncMock, return_value=answer):
                    await self.exchange._update_trading_fees()

                self.assertEqual({}, self.exchange._trading_fees)

    async def test_update_trading_fees_all_alternate_trades_preserves_existing_cache(self):
        """The last known rates should be preserved when there are no new ones. HB-5.2c: that is when /tradingfees fails or
        its answer cannot be used."""
        # Pre-populate cache
        self.exchange._trading_fees = {
            "maker_fee": Decimal("0.001"),
            "taker_fee": Decimal("0.002"),
        }
        self.exchange._trading_fees_last_computed = 0

        for answers in ([{"makerFee": None, "takerFee": None}], [{"error": {"code": 500, "message": "error"}}],
                        [IOError("HTTP status is 503")]):
            with self.subTest(answers=answers):
                with patch.object(self.exchange, '_api_get', new_callable=AsyncMock, side_effect=answers) as api_get:
                    await self.exchange._update_trading_fees()

                self.assertEqual(1, api_get.await_count)
                # Original cached values should still be there
                self.assertEqual(Decimal("0.001"), self.exchange._trading_fees["maker_fee"])
                self.assertEqual(Decimal("0.002"), self.exchange._trading_fees["taker_fee"])
