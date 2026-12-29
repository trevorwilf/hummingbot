from decimal import Decimal

from pydantic import ConfigDict, Field, SecretStr, field_validator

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
    # Nobody is asked for it. But the schema of the config cannot be made if a field has no prompt.
    connector: str = Field(
        default="crypto_com",
        json_schema_extra={
            "prompt": "What is your connector?",
            "prompt_on_new": False,
        }
    )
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
    model_config = ConfigDict(title="crypto_com", hide_input_in_errors=True)  # an error does not repeat what was typed

    @field_validator("crypto_com_api_key", "crypto_com_secret_key")
    @classmethod
    def validate_is_not_empty(cls, v: SecretStr) -> SecretStr:
        """
        Whoever only presses Enter keeps the keys that are there. A connector that only looks at the market is made with empty
        texts, but these never come through this config.
        """
        if not v.get_secret_value().strip():
            raise ValueError("This must not be empty.")
        return v


KEYS = CryptoComConfigMap.model_construct()
