from decimal import Decimal
from unittest import TestCase

from hummingbot.core.utils.fixed_rate_source import FixedRateSource


class FixedRateSourceTests(TestCase):

    def test_look_for_unconfigured_pair_rate(self):
        rate_source = FixedRateSource()
        self.assertIsNone(rate_source.get_pair_rate("BTC-USDT"))

    def test_get_rate(self):
        rate_source = FixedRateSource()
        rate_source.add_rate("BTC-USDT", Decimal(40000))

        self.assertEqual(rate_source.get_pair_rate("BTC-USDT"), Decimal(40000))

    def test_get_rate_when_inverted_pair_is_configured(self):
        rate_source = FixedRateSource()
        rate_source.add_rate("BTC-USDT", Decimal(40000))

        self.assertEqual(rate_source.get_pair_rate("USDT-BTC"), Decimal(1) / Decimal(40000))

    def test_an_unusable_configured_rate_is_no_rate(self):
        for rate in ("0", "-1", "NaN", "Infinity"):
            with self.subTest(rate=rate):
                rate_source = FixedRateSource()
                rate_source.add_rate("BTC-USDT", Decimal(rate))

                self.assertIsNone(rate_source.get_pair_rate("BTC-USDT"))
                self.assertIsNone(rate_source.get_pair_rate("USDT-BTC"))

    def test_string_representation(self):
        self.assertEqual(str(FixedRateSource()), "fixed rates")
