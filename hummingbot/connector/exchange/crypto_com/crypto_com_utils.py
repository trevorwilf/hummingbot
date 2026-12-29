from decimal import Decimal

from pydantic import ConfigDict, Field, SecretStr

from hummingbot.client.config.config_data_types import BaseConnectorConfigMap
from hummingbot.core.data_type.trade_fee import TradeFeeSchema

CENTRALIZED = True

EXAMPLE_PAIR = "BTC-USD"

# From the public fee table. That it holds for a US account is not proven, see C-3 in docs/crypto_com_unproven.md.
DEFAULT_FEES = TradeFeeSchema(
    maker_percent_fee_decimal=Decimal("0.0025"),
    taker_percent_fee_decimal=Decimal("0.005"),
)


class CryptoComConfigMap(BaseConnectorConfigMap):
    connector: str = "crypto_com"
    crypto_com_api_key: SecretStr = Field(
        default=...,
        json_schema_extra={
            "prompt": "Enter your Crypto.com API key",
            "is_secure": True,
            "is_connect_key": True,
            "prompt_on_new": True,
        }
    )
    crypto_com_secret_key: SecretStr = Field(
        default=...,
        json_schema_extra={
            "prompt": "Enter your Crypto.com secret key",
            "is_secure": True,
            "is_connect_key": True,
            "prompt_on_new": True,
        }
    )
    model_config = ConfigDict(title="crypto_com")


KEYS = CryptoComConfigMap.model_construct()
