from decimal import Decimal

from pydantic import ConfigDict, Field, SecretStr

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
    connector: str = "webull"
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


KEYS = WebullConfigMap.model_construct()
