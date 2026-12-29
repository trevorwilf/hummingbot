"""What the settings of the bot find out about this connector."""
from pydantic import ConfigDict, Field, SecretStr

import hummingbot.connector.exchange.robinhood.robinhood_constants as CONSTANTS
from hummingbot.client.config.config_data_types import BaseConnectorConfigMap
from hummingbot.core.data_type.trade_fee import TradeFeeSchema

CENTRALIZED = True

EXAMPLE_PAIR = "BTC-USD"

# An estimate, see STANDARD_FEE. This is an object of its own and not the one of the constants: the settings write what the owner
# has set over the one that they find here.
DEFAULT_FEES = TradeFeeSchema(
    maker_percent_fee_decimal=CONSTANTS.STANDARD_FEE,
    taker_percent_fee_decimal=CONSTANTS.STANDARD_FEE,
)


# The keys go to the trading connector only. For prices alone MarketDataProvider makes a second connector with a throttler of
# its own, but the limits of Robinhood count for the account. So nothing here gives that one the keys, and it sends nothing.
class RobinhoodConfigMap(BaseConnectorConfigMap):
    connector: str = "robinhood"
    robinhood_api_key: SecretStr = Field(
        default=...,
        json_schema_extra={
            "prompt": "Enter your Robinhood Crypto API key",
            "is_secure": True,
            "is_connect_key": True,
            "prompt_on_new": True,
        }
    )
    robinhood_private_key: SecretStr = Field(
        default=...,
        json_schema_extra={
            "prompt": "Enter your Robinhood Crypto private key (the base64 text of 32 bytes)",
            "is_secure": True,
            "is_connect_key": True,
            "prompt_on_new": True,
        }
    )
    model_config = ConfigDict(title="robinhood")


KEYS = RobinhoodConfigMap.model_construct()
