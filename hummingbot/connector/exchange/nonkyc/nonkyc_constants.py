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
ORDER_WITH_TRADES_PATH_URL = "/getorderwithtrades"  # one order with all its trades, by exchange id or client order id
ORDER_INFO_PATH_URL = "/getorder"  # the same without the trades; the connector does not use it
CANCEL_ALL_ORDERS_PATH_URL = "/cancelallorders"
TRADING_FEES_PATH_URL = "/tradingfees"  # the maker and the taker rate of the account, in percent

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
# Pages that the poll of all fills may read per polling cycle. What is left is read in the next cycle.
ACCOUNT_TRADES_MAX_PAGES_PER_CYCLE = 10
# Seconds read again at every poll, for trades that are listed late and for clocks that differ.
ACCOUNT_TRADES_OVERLAP = 10 * ONE_MINUTE
# Seconds the first poll after a start looks back at least. The owner allows outages of up to five days.
ACCOUNT_TRADES_START_LOOKBACK = 6 * ONE_DAY

# Reading /account/orders: 80 rows unless `limit` asks for more, up to 3000. It cannot be paged. A list as long as the
# limit may be incomplete.
ACCOUNT_ORDERS_LIMIT = 3000

# "Order not found" ends an order only after this many misses in a row. The first of them is at least this many seconds
# after the creation, and the last one as many after the first. A request is given up after five minutes (the default of
# aiohttp), so an order can appear that late.
ORDER_NOT_FOUND_MIN_MISSES = 3
ORDER_NOT_FOUND_MIN_SECONDS = 5 * ONE_MINUTE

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
# NonKYC publishes no numbers. It documents HTTP 429, with a `Retry-After` header when it
# knows how long to wait, and code 1034 for a key that is blocked for a while. Both are
# respected by RequestGate in nonkyc_web_utils.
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

# Estimated -- NonKYC publishes no numbers
MAX_REQUEST = 5000

RATE_LIMITS = [
    # Pools (estimated values — NonKYC publishes no numbers)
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

    # These are read-only status polls: they must NOT draw from the ORDERS pools, or
    # status polling during refresh waves starves create/cancel capacity.
    RateLimit(limit_id=ORDER_INFO_PATH_URL, limit=MAX_REQUEST, time_interval=ONE_MINUTE,
              linked_limits=[LinkedLimitWeightPair(REQUEST_WEIGHT, 4),
                             LinkedLimitWeightPair(RAW_REQUESTS, 1)]),
    RateLimit(limit_id=ORDER_WITH_TRADES_PATH_URL, limit=MAX_REQUEST, time_interval=ONE_MINUTE,
              linked_limits=[LinkedLimitWeightPair(REQUEST_WEIGHT, 4),
                             LinkedLimitWeightPair(RAW_REQUESTS, 1)]),

    RateLimit(limit_id=TRADING_FEES_PATH_URL, limit=MAX_REQUEST, time_interval=ONE_MINUTE,
              linked_limits=[LinkedLimitWeightPair(REQUEST_WEIGHT, 4),
                             LinkedLimitWeightPair(RAW_REQUESTS, 1)]),
]

# The API key is blocked for a while. For this many seconds only cancellations are sent then, and a request for the
# status of one order in each interval.
KEY_BLOCKED_ERROR_CODE = "1034"
KEY_BLOCKED_PAUSE = 5 * ONE_MINUTE
KEY_BLOCKED_STATUS_INTERVAL = ONE_MINUTE

# The published codes that say that a creation was refused. Any other one leaves it open whether the order exists.
CREATION_REFUSAL_ERROR_CODES = frozenset(
    {"400", "2001", "10001", "20001", "403", "1002", KEY_BLOCKED_ERROR_CODE, "429"})

ORDER_NOT_EXIST_ERROR_CODE = 20002
ORDER_NOT_EXIST_MESSAGE = "Order not found"

UNKNOWN_ORDER_ERROR_CODE = 20002
UNKNOWN_ORDER_MESSAGE = "Active order not found for cancellation"
