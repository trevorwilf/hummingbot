"""The Exchange of Crypto.com, as docs/crypto_com/common_reference.md describes it.

What a real account has shown so far, and what is still open, is in docs/crypto_com_unproven.md.

The address below is the only one in this file. A test looks for others.
"""
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.data_type.in_flight_order import OrderState

EXCHANGE_NAME = "crypto_com"

REST_URL = "https://api.crypto.com/exchange/v1"

# The methods. Each of them is also the end of its address and the name of its rate limit.
CREATE_ORDER_METHOD = "private/create-order"
CANCEL_ORDER_METHOD = "private/cancel-order"
ORDER_DETAIL_METHOD = "private/get-order-detail"
OPEN_ORDERS_METHOD = "private/get-open-orders"
ORDER_HISTORY_METHOD = "private/get-order-history"
USER_BALANCE_METHOD = "private/user-balance"
INSTRUMENTS_METHOD = "public/get-instruments"
BOOK_METHOD = "public/get-book"
TICKERS_METHOD = "public/get-tickers"
# These three are not called. They have no rate limit below, so a request for one of them fails before it is sent.
FEE_RATE_METHOD = "private/get-fee-rate"
INSTRUMENT_FEE_RATE_METHOD = "private/get-instrument-fee-rate"
TRADES_METHOD = "private/get-trades"

# Budgets far below the documented limits, which count per key and method, and per internet address for public methods. They
# are constants, and each process has its own: one bot per account. What is left has room for the balances of the API.
RATE_LIMITS = [
    RateLimit(limit_id=ORDER_DETAIL_METHOD, limit=10, time_interval=1),  # documented: 30 per 100 ms
    RateLimit(limit_id=CREATE_ORDER_METHOD, limit=5, time_interval=1),  # documented: 15 per 100 ms
    RateLimit(limit_id=CANCEL_ORDER_METHOD, limit=5, time_interval=1),  # documented: 15 per 100 ms
    RateLimit(limit_id=OPEN_ORDERS_METHOD, limit=1, time_interval=1),  # documented: 3 per 100 ms
    RateLimit(limit_id=USER_BALANCE_METHOD, limit=1, time_interval=1),  # documented: 3 per 100 ms
    RateLimit(limit_id=ORDER_HISTORY_METHOD, limit=1, time_interval=2),  # documented: 1 per second
    RateLimit(limit_id=INSTRUMENTS_METHOD, limit=10, time_interval=1),  # documented: 100 per second
    RateLimit(limit_id=BOOK_METHOD, limit=10, time_interval=1),  # documented: 100 per second
    RateLimit(limit_id=TICKERS_METHOD, limit=10, time_interval=1),  # documented: 100 per second
]

# An order that is ACTIVE with a `cumulative_quantity` above zero is partly filled. Its state alone does not say so.
ORDER_STATE = {
    "PENDING": OrderState.OPEN,
    "NEW": OrderState.OPEN,
    "ACTIVE": OrderState.OPEN,
    "FILLED": OrderState.FILLED,
    "CANCELED": OrderState.CANCELED,
    "EXPIRED": OrderState.CANCELED,
    "REJECTED": OrderState.FAILED,
}

CRYPTO_COM_SPOT_INST_TYPE = "CCY_PAIR"
CRYPTO_COM_BOOK_POLL_INTERVAL = 2.0
CRYPTO_COM_BOOK_DEPTH = 20
CRYPTO_COM_HISTORY_LIMIT = 100
CRYPTO_COM_HISTORY_MARGIN = 60

# The only currency that this connector trades against.
QUOTE_CURRENCY = "USD"

# Each request of a poll for prices has this long, in seconds. A poll is over when its last request is, and the next one waits
# for it. So this is shorter than CRYPTO_COM_BOOK_POLL_INTERVAL: a book without an answer does not make the others wait. It is
# also far below QUOTE_REQUEST_TIMEOUT of the shared base, which ends the whole poll and takes the prices of all pairs with it.
CRYPTO_COM_QUOTE_REQUEST_TIMEOUT = 1.8

# Each page of the list of the instruments has this long, in seconds. Only one read of the list is under way at a time, so an
# answer that never comes would hold up the trading rules and the prices for as long as the web layer waits, five minutes.
CRYPTO_COM_INSTRUMENTS_REQUEST_TIMEOUT = 10.0

# The list of the instruments can come in pages. One that does not end after so many of them is not taken.
MAX_INSTRUMENT_PAGES = 100

MAX_CLIENT_ORDER_ID_LENGTH = 36

# What an exchange order id looks like, and the largest one: a whole number above zero, and an int64 in the documentation.
ORDER_ID_PATTERN = r"[1-9][0-9]{0,18}"
MAX_ORDER_ID = 2 ** 63 - 1
# The name of a currency, like USD, 1INCH or USD_Stable_Coin. The one of a fee goes into the log and into the records, so nothing
# else passes. The length is our own choice.
CURRENCY_PATTERN = r"[A-Za-z0-9_]{1,20}"

# Codes are compared as texts: the documentation has them as numbers, and a text has to mean the same.
SUCCESS_CODE = "0"
CRYPTO_COM_NOT_FOUND_CODE = "40401"
TOO_MANY_REQUESTS_CODE = "42901"

# HTTP status and code of the two answers whose documented words say that there is nothing to cancel: "Not found" and "No active
# order". What the exchange really answers to the cancel of an order that has ended is not documented. These two prove nothing
# about the order either. They only lead to a look at it at once, and after any other error the next pass does that.
NOTHING_TO_CANCEL = frozenset({(200, CRYPTO_COM_NOT_FOUND_CODE), (500, "316")})

# What the documentation calls the codes that the methods above can answer with. An error text has these words and never the
# ones of the answer.
CODE_NAMES = {
    "202": "ACCOUNT_IS_SUSPENDED",
    "204": "DUPLICATE_CLORDID",
    "205": "DUPLICATE_ORDERID",
    "208": "INSTRUMENT_NOT_TRADABLE",
    "209": "INVALID_INSTRUMENT",
    "212": "INVALID_ORDERID",
    "213": "INVALID_ORDERQTY",
    "218": "INVALID_ORDTYPE",
    "219": "INVALID_EXECINST",
    "220": "INVALID_SIDE",
    "221": "INVALID_TIF",
    "223": "NO_CLORDID",
    "224": "REJ_BY_MATCHING_ENGINE",
    "306": "INSUFFICIENT_AVAILABLE_BALANCE",
    "307": "INVALID_ORDSTATUS",
    "308": "INVALID_PRICE",
    "309": "MARKET_IS_NOT_OPEN",
    "312": "ORDER_PRICE_GREATER_THAN_LIMITUPPRICE",
    "313": "ORDER_PRICE_LESS_THAN_LIMITDOWNPRICE",
    "314": "EXCEEDS_MAX_ORDER_SIZE",
    "315": "FAR_AWAY_LIMIT_PRICE",
    "316": "NO_ACTIVE_ORDER",
    "318": "EXCEEDS_MAX_ALLOWED_ORDERS",
    "321": "EXCEEDS_MAX_AVAILABLE_BALANCE",
    "401": "ACCOUNT_DOES_NOT_EXIST",
    "406": "ACCOUNT_IS_NOT_ACTIVE",
    "410": "USER_IS_NOT_ACTIVE",
    "415": "BELOW_MIN_ORDER_SIZE",
    "40001": "BAD_REQUEST",
    "40002": "METHOD_NOT_FOUND",
    "40003": "INVALID_REQUEST",
    "40004": "MISSING_OR_INVALID_ARGUMENT",
    "40005": "INVALID_DATE",
    "40006": "DUPLICATE_REQUEST",
    "40101": "UNAUTHORIZED",
    "40102": "INVALID_NONCE",
    "40103": "IP_ILLEGAL",
    "40104": "USER_TIER_INVALID",
    CRYPTO_COM_NOT_FOUND_CODE: "NOT_FOUND",
    "40801": "REQUEST_TIMEOUT",
    TOO_MANY_REQUESTS_CODE: "TOO_MANY_REQUESTS",
    "43005": "POST_ONLY_REJ",
    "43012": "SELF_TRADE_PREVENTION",
    "50001": "ERR_INTERNAL",
    "120009": "REJECTED",
    "130008": "NON_APPLICABLE",
}

# The codes that say that the sender is not let in: key or signature, time of the request, internet address, kind of user. No
# other private request would get through either.
AUTH_REFUSAL_CODES = frozenset({"40101", "40102", "40103", "40104"})
# The HTTP statuses that say it by themselves in the answer to a signed request, whatever comes with them, and also if nothing
# does. The documentation has only the first one, with three of these codes.
AUTH_REFUSAL_STATUSES = frozenset({401, 403})

# The codes that say that an order was refused, so that none exists. The documentation has each of them with HTTP 400, and its
# text names what is wrong with the order itself: instrument, quantity, type, side, time in force, price, size, or the number of
# orders. Each other code leaves it open whether the order exists. Left out on purpose: a duplicate id (the order may be there),
# too many requests, a timeout, what is about the request or its sender and not about the order (40004, 40101 to 40104), what
# the matching engine says about an order that had already reached it, and every code that the documentation has under HTTP 500.
# The last ones sound clear in part, like 306 for too little money, but after an HTTP 5xx the outcome of an order is unknown, and
# it is looked up. With another HTTP status than 400 a code below is not the documented answer: see _is_place_refusal.
CRYPTO_COM_PLACE_REFUSAL_CODES = frozenset({"208", "209", "213", "218", "220", "221", "308", "314", "315", "318"})
