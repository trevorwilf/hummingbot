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

    @property
    def use_auth_for_public_endpoints(self) -> bool:
        """
        MarketDataProvider looks at this when it makes a connector that only reads prices. True: that one gets the keys of the
        owner, because Robinhood gives no price without them. As long as one of the two is missing it is False. The connector
        gets empty texts then, can be built all the same, and says at its first request what is missing.

        Not a field: the owner would be asked for it, and the connector would get it as an argument that it does not have.
        """
        keys = [getattr(self, name, None) for name in ("robinhood_api_key", "robinhood_private_key")]
        return all(key is not None and key.get_secret_value() != "" for key in keys)


KEYS = RobinhoodConfigMap.model_construct()
