"""Webull, crypto on the spot market only. The paths, words and limits are the documented ones (docs/webull). Nobody has called
this interface yet, so none of them is proven. Times are in seconds."""
from decimal import Decimal

from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.data_type.in_flight_order import OrderState

EXCHANGE_NAME = "webull"

# The only address. The reference pages of the documentation print one for trying things out instead: never copy it.
REST_URL = "https://api.webull.com"

ACCOUNTS_PATH_URL = "/trading/accounts/list"
BALANCES_PATH_URL = "/trading/assets/balances/get"
POSITIONS_PATH_URL = "/trading/assets/positions/list"
PLACE_ORDER_PATH_URL = "/trading/orders/place"
CANCEL_ORDER_PATH_URL = "/trading/orders/cancel"
ORDER_PATH_URL = "/trading/orders/get"
OPEN_ORDERS_PATH_URL = "/trading/orders/open-orders/list"
PAST_ORDERS_PATH_URL = "/trading/orders/historical-orders/list"
INSTRUMENTS_PATH_URL = "/trading/instruments/crypto/profiles/list"
SNAPSHOTS_PATH_URL = "/market-data/crypto/snapshots/list"
BARS_PATH_URL = "/market-data/crypto/bars/list"  # nothing calls it

# The exchange counts per app key and endpoint, so no pool is linked to another one. Each budget is below the documented limit
# and is written in the short window of the exchange: 30 in a minute would let 30 go at once where it takes 2 in 2 seconds.
# These are constants, and each process counts for itself: one bot per app key. The path of the bars has no budget, because
# nothing calls it.
RATE_LIMITS = [
    RateLimit(limit_id=ACCOUNTS_PATH_URL, limit=1, time_interval=10),
    RateLimit(limit_id=BALANCES_PATH_URL, limit=1, time_interval=2),
    RateLimit(limit_id=POSITIONS_PATH_URL, limit=1, time_interval=2),
    RateLimit(limit_id=ORDER_PATH_URL, limit=1, time_interval=2),
    RateLimit(limit_id=OPEN_ORDERS_PATH_URL, limit=1, time_interval=2),
    RateLimit(limit_id=PAST_ORDERS_PATH_URL, limit=1, time_interval=2),
    RateLimit(limit_id=SNAPSHOTS_PATH_URL, limit=1, time_interval=2),
    RateLimit(limit_id=INSTRUMENTS_PATH_URL, limit=6, time_interval=60),
    RateLimit(limit_id=PLACE_ORDER_PATH_URL, limit=60, time_interval=60),
    RateLimit(limit_id=CANCEL_ORDER_PATH_URL, limit=60, time_interval=60),
]

# What the words of the exchange mean. Two of them need the running total of the fills too: with a fill SUBMITTED means
# PARTIALLY_FILLED, and FAILED means CANCELED after the fills are booked. An expired order is reported as CANCELLED. A word that
# is not listed changes nothing.
ORDER_STATE = {
    "PENDING": OrderState.OPEN,
    "SUBMITTED": OrderState.OPEN,
    "PARTIAL_FILLED": OrderState.PARTIALLY_FILLED,
    "FILLED": OrderState.FILLED,
    "CANCELLED": OrderState.CANCELED,
    "FAILED": OrderState.FAILED,
}

# What each order in the answer about one order has to have, all of them texts: reference_order-detail.md calls them required.
WEBULL_REQUIRED_ORDER_FIELDS = (
    "client_order_id", "entrust_type", "order_id", "order_type", "place_time_at", "side", "status", "symbol", "time_in_force",
    "total_quantity")

# The only values that this connector works with. A row of an answer with any other one is left out. Only a position with a type
# that is not documented makes the whole answer unusable: it can be a coin.
WEBULL_ACCOUNT_CLASS = "CRYPTO"
WEBULL_CATEGORY = "US_CRYPTO"
WEBULL_TRADABLE_STATUS = "OC"  # CO can only be sold and NT not be traded at all
WEBULL_POSITION_TYPE = "CRYPTO"
WEBULL_OTHER_POSITION_TYPES = ("EQUITY", "OPTION", "FUTURES", "EVENT")
WEBULL_CURRENCY = "USD"

WEBULL_MIN_ORDER_USD = Decimal("2")
# After a sell this much of the coin has to be left. The margin is for a price that falls until the order arrives.
WEBULL_MIN_REMAINING_USD = Decimal("2")
WEBULL_RESIDUAL_MARGIN = Decimal("0.25")
# What a buy holds, in USD, while nobody knows the fee: more than any account has, so no money is available and no buy is sent.
# Not infinite, because the base class works out a part of it.
WEBULL_COST_WITHOUT_FEE = Decimal("1E+12")
WEBULL_QUOTE_MAX_AGE = 60.0
WEBULL_MAX_SYMBOLS_PER_SNAPSHOT = 20

# A complete read has its own endpoint budget and runs independently of the order polls.
WEBULL_HISTORY_POLL_INTERVAL = 300.0
WEBULL_HISTORY_RETRY_INTERVAL = 30.0
# The extra 61 days include unfilled cancellations. Allow for the two-second budget per page and
# the throttler's safety margin, but keep a separate deadline for a single stalled request.
WEBULL_HISTORY_MAX_PAGES = 100
WEBULL_HISTORY_TIMEOUT = 240.0
WEBULL_HISTORY_PAGE_TIMEOUT = 30.0
WEBULL_GTC_DAYS = 60  # Documented typical lifetime, see W-6 and W-17.

# The first of these two can mean the second one: question 19 of docs/webull/trade-api_faq.md.
WEBULL_REFUSED_CREDENTIALS_MESSAGE = (
    "Webull refused the credentials of a request (HTTP 401). There are two possible causes, and the answer does not tell"
    " which one it is. The token: webull_access_token is missing, not confirmed in the app or no longer valid. The"
    " signature: webull_app_key or webull_app_secret is wrong, or the clock of this computer is.")

# The codes of an HTTP 417 that prove that an order was not placed: only those that docs/webull gives for a request to place one.
# With any other code nobody knows, so the order stays tracked and is looked up. That goes for a lack of buying power too:
# question 12 of trade-api_faq.md has a code for it, but not whether it comes with the request or as a later end of the order.
WEBULL_PLACE_REFUSAL_CODES = frozenset({
    "OPENAPI_NO_NIGHT_TRADING_TIME",  # reference_common-order-place.md, the example of the answer 417
    "TRADING_SESSION_MUST_BE_CORE",  # trade-api_faq.md, question 7
})
WEBULL_MAX_DECIMAL_PLACES = 8  # of a price and of an amount in an order

# HTTP 417 with this code and exactly this text says that the exchange does not have the order. The code alone does not.
WEBULL_NOT_FOUND_CODE = "OPENAPI_PARAM_ERR"
WEBULL_NOT_FOUND_MESSAGE = "Order not present."
