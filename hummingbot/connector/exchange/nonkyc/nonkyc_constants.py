from hummingbot.core.api_throttler.data_types import LinkedLimitWeightPair, RateLimit
from hummingbot.core.data_type.in_flight_order import OrderState

# NonKYC has a single domain. This constant is retained for compatibility with
# the ExchangePyBase domain parameter interface but is not used in URL construction.
DEFAULT_DOMAIN = "nonkyc"
EXCHANGE_NAME = "nonkyc"

# Base urls
REST_URL = "https://api.nonkyc.io/api/"
# WebSocket endpoint — use the officially documented endpoint.
# wss://api.nonkyc.io is a known alias that still works but is not documented.
WS_URL = "wss://ws.nonkyc.io"

API_VERSION = "v2"

BROKER_ID = "hummingbot"
HBOT_ORDER_ID_PREFIX = "HBOT-"
MAX_ORDER_ID_LEN = 32

# Public Nonkyc API endpoints — current
SERVER_TIME_PATH_URL = "/time"
TICKER_INFO_PATH_URL = "/ticker"
TICKER_BOOK_PATH_URL = "/tickers"
MARKETS_INFO_PATH_URL = "/market/getlist"
MARKET_ORDERBOOK_PATH_URL = "/market/orderbook"
PING_PATH_URL = "/info"
SUPPORTED_SYMBOL_PATH_URL = "/asset/getlist"

# Deprecated public endpoints (old API, still functional but superseded)
SERVER_TIME_API_URL = "https://nonkyc.io/api/v2/getservertime"  # Deprecated: use SERVER_TIME_PATH_URL (/time)
ORDERBOOK_SNAPSHOT_PATH_URL = "/orderbook"  # Deprecated: use MARKET_ORDERBOOK_PATH_URL (/market/orderbook)

# Private Nonkyc API endpoints — current
USER_BALANCES_PATH_URL = "/balances"
ACCOUNT_TRADES_PATH_URL = "/account/trades"
CREATE_ORDER_PATH_URL = "/createorder"
CANCEL_ORDER_PATH_URL = "/cancelorder"
ACCOUNT_ORDERS_PATH_URL = "/account/orders"
ORDER_INFO_PATH_URL = "/getorder"
CANCEL_ALL_ORDERS_PATH_URL = "/cancelallorders"

# Deprecated private endpoints
USER_TRADES_PATH_URL = "/gettrades"  # Deprecated: use ACCOUNT_TRADES_PATH_URL
USER_TRADES_SINCE_A_TIMESTAMP_PATH_URL = "/gettradessince"  # Deprecated: use ACCOUNT_TRADES_PATH_URL with since param

# Ws public methods
WS_METHOD_SUBSCRIBE_ORDERBOOK = "subscribeOrderbook"
WS_METHOD_SUBSCRIBE_TRADES = "subscribeTrades"
WS_METHOD_UNSUBSCRIBE_ORDERBOOK = "unsubscribeOrderbook"
WS_METHOD_UNSUBSCRIBE_TRADES = "unsubscribeTrades"

# Ws private methods
WS_METHOD_SUBSCRIBE_USER_ORDERS = "subscribeReports"
WS_METHOD_SUBSCRIBE_USER_BALANCE = "subscribeBalances"

# Websocket event types
DIFF_EVENT_TYPE = "updateOrderbook"
SNAPSHOT_EVENT_TYPE = "snapshotOrderbook"
TRADE_EVENT_TYPE = "updateTrades"
SNAPSHOT_TRADES_EVENT_TYPE = "snapshotTrades"

# Order book depth — used by both REST snapshot and WS subscription.
# Must be identical so that all snapshot levels are kept fresh by WS diffs.
ORDERBOOK_DEPTH = 100

WS_HEARTBEAT_TIME_INTERVAL = 30

# Rate Limit time intervals in seconds
ONE_MINUTE = 60
ONE_SECOND = 1
ONE_DAY = 86400

# Reading /account/trades (observed 2026-12-24, see upgrade/NONKYC_CONTRACT.md): newest first, 80 rows unless `limit`
# asks for more, never more than 500. `skip` pages by rows, `since` filters by time in milliseconds.
ACCOUNT_TRADES_PAGE_LIMIT = 500
# Pages that all walks through the trades together may read per polling cycle. What is left is read in the next cycle.
# While the exchange does not find an order, one of them is kept for the walks that look for such orders.
ACCOUNT_TRADES_MAX_PAGES_PER_CYCLE = 10
# Seconds read again at every poll, for trades that are listed late and for clocks that differ.
ACCOUNT_TRADES_OVERLAP = 10 * ONE_MINUTE
# Seconds the first poll after a start looks back at least. The owner allows outages of up to five days.
ACCOUNT_TRADES_START_LOOKBACK = 6 * ONE_DAY

# Reading /account/orders (observed 2026-12-24): there is no paging. A list as long as the limit may be incomplete. For a
# limit of 1000 only 800 rows came, and nobody knows whether that was all, so the limit stays below that.
ACCOUNT_ORDERS_LIMIT = 500

# "Order not found" ends an order only after this many looks that did not show it anywhere, over at least this many
# seconds. A request is given up after five minutes (the default of aiohttp), so an order can appear that late.
ORDER_NOT_FOUND_MIN_LOOKS = 3
ORDER_NOT_FOUND_MIN_SECONDS = 5 * ONE_MINUTE
# Orders of unknown owner that one such look asks for at most. The next look asks for the others.
ORDER_NOT_FOUND_MAX_LOOKUPS = 10

# Order params
SIDE_BUY = "buy"
SIDE_SELL = "sell"

ORDER_STATE = {
    "New": OrderState.OPEN,
    "new": OrderState.OPEN,
    "Active": OrderState.OPEN,
    "active": OrderState.OPEN,
    "Partly Filled": OrderState.PARTIALLY_FILLED,
    "partly filled": OrderState.PARTIALLY_FILLED,
    "partlyFilled": OrderState.PARTIALLY_FILLED,
    "Filled": OrderState.FILLED,
    "filled": OrderState.FILLED,
    "Cancelled": OrderState.CANCELED,
    "cancelled": OrderState.CANCELED,
    "Canceled": OrderState.CANCELED,
    "canceled": OrderState.CANCELED,
    "Expired": OrderState.CANCELED,
    "expired": OrderState.CANCELED,
    "Rejected": OrderState.FAILED,
    "rejected": OrderState.FAILED,
    "Suspended": OrderState.PENDING_CREATE,
    "suspended": OrderState.PENDING_CREATE,
}

# Rate Limit Type
REQUEST_WEIGHT = "REQUEST_WEIGHT"
ORDERS = "ORDERS"
ORDERS_24HR = "ORDERS_24HR"
RAW_REQUESTS = "RAW_REQUESTS"

# ============================================================================
# RATE LIMITS -- ESTIMATED VALUES
# ============================================================================
# NonKYC does not publish rate limit documentation or return rate limit headers.
# Live testing (2026-03-29) showed 25+ rapid requests succeeded without throttling.
# These conservative estimates should be safe. If you observe 429s, reduce the limits.
# Private endpoints may have stricter unpublished limits than public ones.
#
# If you encounter HTTP 429 ("Too Many Requests") errors in hummingbot logs:
#   1. Reduce MAX_REQUEST (e.g., from 5000 to 2000)
#   2. Increase REQUEST_WEIGHT time_interval (e.g., from 60s to 120s)
#
# If bot performance feels sluggish (slow order placement, delayed updates):
#   1. Increase MAX_REQUEST cautiously
#   2. Reduce weight values on frequently-used endpoints
#
# Monitor logs for "Rate limit" warnings from the AsyncThrottler.
# ============================================================================

# Estimated -- NonKYC doesn't publish rate limit docs
MAX_REQUEST = 5000

RATE_LIMITS = [
    # Pools (estimated values — NonKYC does not publish rate limit documentation)
    RateLimit(limit_id=REQUEST_WEIGHT, limit=6000, time_interval=ONE_MINUTE),
    RateLimit(limit_id=ORDERS, limit=50, time_interval=10 * ONE_SECOND),
    RateLimit(limit_id=ORDERS_24HR, limit=160000, time_interval=ONE_DAY),
    RateLimit(limit_id=RAW_REQUESTS, limit=61000, time_interval=5 * ONE_MINUTE),
    # Weighted Limits
    RateLimit(limit_id=TICKER_INFO_PATH_URL, limit=MAX_REQUEST, time_interval=ONE_MINUTE,
              linked_limits=[LinkedLimitWeightPair(REQUEST_WEIGHT, 2),
                             LinkedLimitWeightPair(RAW_REQUESTS, 1)]),
    RateLimit(limit_id=TICKER_BOOK_PATH_URL, limit=MAX_REQUEST, time_interval=ONE_MINUTE,
              linked_limits=[LinkedLimitWeightPair(REQUEST_WEIGHT, 4),
                             LinkedLimitWeightPair(RAW_REQUESTS, 1)]),
    RateLimit(limit_id=MARKETS_INFO_PATH_URL, limit=MAX_REQUEST, time_interval=ONE_MINUTE,
              linked_limits=[LinkedLimitWeightPair(REQUEST_WEIGHT, 20),
                             LinkedLimitWeightPair(RAW_REQUESTS, 1)]),
    RateLimit(limit_id=MARKET_ORDERBOOK_PATH_URL, limit=MAX_REQUEST, time_interval=ONE_MINUTE,
              linked_limits=[LinkedLimitWeightPair(REQUEST_WEIGHT, 100),
                             LinkedLimitWeightPair(RAW_REQUESTS, 1)]),
    RateLimit(limit_id=ORDERBOOK_SNAPSHOT_PATH_URL, limit=MAX_REQUEST, time_interval=ONE_MINUTE,
              linked_limits=[LinkedLimitWeightPair(REQUEST_WEIGHT, 100),
                             LinkedLimitWeightPair(RAW_REQUESTS, 1)]),
    RateLimit(limit_id=SERVER_TIME_PATH_URL, limit=MAX_REQUEST, time_interval=ONE_MINUTE,
              linked_limits=[LinkedLimitWeightPair(REQUEST_WEIGHT, 1),
                             LinkedLimitWeightPair(RAW_REQUESTS, 1)]),
    RateLimit(limit_id=USER_BALANCES_PATH_URL, limit=MAX_REQUEST, time_interval=ONE_MINUTE,
              linked_limits=[LinkedLimitWeightPair(REQUEST_WEIGHT, 20),
                             LinkedLimitWeightPair(RAW_REQUESTS, 1)]),
    RateLimit(limit_id=SERVER_TIME_API_URL, limit=MAX_REQUEST, time_interval=ONE_MINUTE,
              linked_limits=[LinkedLimitWeightPair(REQUEST_WEIGHT, 1),
                             LinkedLimitWeightPair(RAW_REQUESTS, 1)]),
    RateLimit(limit_id=PING_PATH_URL, limit=MAX_REQUEST, time_interval=ONE_MINUTE,
              linked_limits=[LinkedLimitWeightPair(REQUEST_WEIGHT, 1),
                             LinkedLimitWeightPair(RAW_REQUESTS, 1)]),
    RateLimit(limit_id=USER_TRADES_PATH_URL, limit=MAX_REQUEST, time_interval=ONE_MINUTE,
              linked_limits=[LinkedLimitWeightPair(REQUEST_WEIGHT, 20),
                             LinkedLimitWeightPair(RAW_REQUESTS, 1)]),
    RateLimit(limit_id=USER_TRADES_SINCE_A_TIMESTAMP_PATH_URL, limit=MAX_REQUEST, time_interval=ONE_MINUTE,
              linked_limits=[LinkedLimitWeightPair(REQUEST_WEIGHT, 20),
                             LinkedLimitWeightPair(RAW_REQUESTS, 1)]),
    RateLimit(limit_id=ACCOUNT_TRADES_PATH_URL, limit=MAX_REQUEST, time_interval=ONE_MINUTE,
              linked_limits=[LinkedLimitWeightPair(REQUEST_WEIGHT, 20),
                             LinkedLimitWeightPair(RAW_REQUESTS, 1)]),

    RateLimit(limit_id=CREATE_ORDER_PATH_URL, limit=MAX_REQUEST, time_interval=ONE_MINUTE,
              linked_limits=[LinkedLimitWeightPair(REQUEST_WEIGHT, 4),
                             LinkedLimitWeightPair(ORDERS, 1),
                             LinkedLimitWeightPair(ORDERS_24HR, 1),
                             LinkedLimitWeightPair(RAW_REQUESTS, 1)]),

    RateLimit(limit_id=CANCEL_ORDER_PATH_URL, limit=MAX_REQUEST, time_interval=ONE_MINUTE,
              linked_limits=[LinkedLimitWeightPair(REQUEST_WEIGHT, 4),
                             LinkedLimitWeightPair(ORDERS, 1),
                             LinkedLimitWeightPair(ORDERS_24HR, 1),
                             LinkedLimitWeightPair(RAW_REQUESTS, 1)]),

    RateLimit(limit_id=ACCOUNT_ORDERS_PATH_URL, limit=MAX_REQUEST, time_interval=ONE_MINUTE,
              linked_limits=[LinkedLimitWeightPair(REQUEST_WEIGHT, 20),
                             LinkedLimitWeightPair(RAW_REQUESTS, 1)]),

    RateLimit(limit_id=CANCEL_ALL_ORDERS_PATH_URL, limit=MAX_REQUEST, time_interval=ONE_MINUTE,
              linked_limits=[LinkedLimitWeightPair(REQUEST_WEIGHT, 10),
                             LinkedLimitWeightPair(ORDERS, 1),
                             LinkedLimitWeightPair(ORDERS_24HR, 1),
                             LinkedLimitWeightPair(RAW_REQUESTS, 1)]),

    # /getorder is a read-only status poll: it must NOT draw from the ORDERS pools, or
    # status polling during refresh waves starves create/cancel capacity.
    RateLimit(limit_id=ORDER_INFO_PATH_URL, limit=MAX_REQUEST, time_interval=ONE_MINUTE,
              linked_limits=[LinkedLimitWeightPair(REQUEST_WEIGHT, 4),
                             LinkedLimitWeightPair(RAW_REQUESTS, 1)])
]

INSUFFICIENT_FUNDS_ERROR_CODE = 20001
# The HTTP statuses that say that a creation was refused, also as the code of an error in an answer with HTTP 200. Any
# other one leaves it open whether the order exists: with 408 and 499, for example, only the connection has ended, and
# 409 can mean that the exchange has the order already.
REFUSAL_HTTP_STATUSES = frozenset({"400", "401", "403", "404", "405", "413", "415", "422", "429"})

ORDER_NOT_EXIST_ERROR_CODE = 20002
ORDER_NOT_EXIST_MESSAGE = "Order not found"

UNKNOWN_ORDER_ERROR_CODE = 20002
UNKNOWN_ORDER_MESSAGE = "Active order not found for cancellation"
