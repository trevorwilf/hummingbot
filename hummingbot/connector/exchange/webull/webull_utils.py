from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional

from pydantic import ConfigDict, Field, SecretStr, ValidationInfo, field_validator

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


def spending_limit(value) -> Decimal:
    # The factory for a connector without keys passes the empty text for a default of zero.
    try:
        limit = Decimal(str(value)) if value != "" else Decimal(0)
    except InvalidOperation:
        limit = Decimal("NaN")
    if not limit.is_finite() or limit < 0:
        raise ValueError("webull_spending_limit_usd must be a finite amount of USD, zero or more.")
    return limit


def spending_since(value, limit: Decimal) -> Optional[datetime]:
    if value in (None, "") and not limit:
        return None
    try:
        moment = value if isinstance(value, datetime) else datetime.fromisoformat(value)
        if moment.utcoffset() is not None:
            return moment.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        pass
    raise ValueError(
        "Set webull_spending_limit_since to a date and time with a time zone, or leave it empty only when "
        "webull_spending_limit_usd is zero.")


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
    # is_connect_key passes these to the trading connector. Only the three credentials above are encrypted.
    # hbot connect assigns fields in this order. The start time must be in place before a positive limit.
    webull_spending_limit_since: str = Field(
        default="",
        json_schema_extra={
            "prompt": "When to start counting Webull purchases (date and time with zone, blank for no limit)",
            "is_connect_key": True,
            "prompt_on_new": False,
        }
    )
    webull_spending_limit_usd: Decimal = Field(
        default=Decimal(0),
        json_schema_extra={
            "prompt": "Webull spending limit in USD (0 for cash only, a positive limit permits linked buys even when "
                      "the crypto account reports zero cash and zero buying power)",
            "is_connect_key": True,
            "prompt_on_new": False,
        }
    )
    model_config = ConfigDict(title="webull", hide_input_in_errors=True)

    @field_validator("webull_spending_limit_usd")
    @classmethod
    def _check_limit(cls, value: Decimal, info: ValidationInfo) -> Decimal:
        limit = spending_limit(value)
        if "webull_spending_limit_since" in info.data:  # absent only if its own validation failed
            spending_since(info.data["webull_spending_limit_since"], limit)
        return limit

    @field_validator("webull_spending_limit_since", mode="before")
    @classmethod
    def _check_since(cls, value, info: ValidationInfo) -> str:
        spending_since(value, info.data.get("webull_spending_limit_usd", Decimal(0)))
        # YAML can read an unquoted date and time as a datetime. Keep the zone when writing it back.
        return value.isoformat() if isinstance(value, datetime) else value or ""

    @field_validator("webull_app_key", "webull_app_secret")
    @classmethod
    def _is_not_empty(cls, value: SecretStr) -> SecretStr:
        """Whoever presses Enter at the question would replace good settings by some that can sign nothing."""
        if not value.get_secret_value().strip():
            raise ValueError("It must not be empty.")
        return value


KEYS = WebullConfigMap.model_construct()
