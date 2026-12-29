from decimal import Decimal

from pydantic import ConfigDict, Field, SecretStr, field_validator

from hummingbot.client.config.config_data_types import BaseConnectorConfigMap
from hummingbot.core.data_type.trade_fee import TradeFeeSchema

CENTRALIZED = True

EXAMPLE_PAIR = "BTC-USD"

# This is an estimate, 1 percent for each side, because Webull publishes no figure for crypto. A fill whose fee Webull does not
# name is booked with it. How the owner checks it: W-5 and W-10 in docs/webull_unproven.md.
DEFAULT_FEES = TradeFeeSchema(
    maker_percent_fee_decimal=Decimal("0.01"),
    taker_percent_fee_decimal=Decimal("0.01"),
)


class WebullConfigMap(BaseConnectorConfigMap):
    # Nobody is asked for this one, but model_json_schema needs a prompt at each field.
    connector: str = Field(
        default="webull",
        json_schema_extra={
            "prompt": "What is your connector?",
            "prompt_on_new": False,
        }
    )
    webull_app_key: SecretStr = Field(
        default=...,
        json_schema_extra={
            "prompt": "Enter your Webull app key",
            "is_secure": True,
            "is_connect_key": True,
            "prompt_on_new": True,
        }
    )
    webull_app_secret: SecretStr = Field(
        default=...,
        json_schema_extra={
            "prompt": "Enter your Webull app secret",
            "is_secure": True,
            "is_connect_key": True,
            "prompt_on_new": True,
        }
    )
    webull_access_token: SecretStr = Field(
        default=SecretStr(""),
        json_schema_extra={
            "prompt": "Enter your Webull access token (leave it empty unless you use two-factor authentication)",
            "is_secure": True,
            "is_connect_key": True,
            "prompt_on_new": True,
        }
    )
    model_config = ConfigDict(title="webull")

    @property
    def use_auth_for_public_endpoints(self) -> bool:
        """
        For MarketDataProvider. If the bot has no connector for Webull, it makes one for the prices, and gives it the saved keys
        only if this is true. Webull answers no request without a signature, also none for prices. False as long as the key or
        the secret is not there: the connector is made with empty ones then, and sends nothing.
        """
        return {"webull_app_key", "webull_app_secret"} <= self.model_fields_set

    @field_validator("webull_app_key", "webull_app_secret")
    @classmethod
    def _is_not_empty(cls, value: SecretStr) -> SecretStr:
        """Whoever presses Enter at the question would replace good settings by some that can sign nothing."""
        if not value.get_secret_value().strip():
            raise ValueError("It must not be empty.")
        return value


KEYS = WebullConfigMap.model_construct()
