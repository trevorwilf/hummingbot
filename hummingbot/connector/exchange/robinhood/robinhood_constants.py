"""The Crypto Trading API of Robinhood, version 2. All of it is taken from the documentation, nothing was tried with an account.

There is one address in this file, and no other one may come in: the gate of the stack without a VPN lets through what stands
here between double quotes.
"""
from decimal import Decimal

from hummingbot.core.api_throttler.data_types import LinkedLimitWeightPair, RateLimit
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.trade_fee import TradeFeeSchema

EXCHANGE_NAME = "robinhood"

REST_URL = "https://trading.robinhood.com"

# Each request has to be signed, also one for prices.
ACCOUNTS_PATH_URL = "/api/v2/crypto/trading/accounts/"
TRADING_PAIRS_PATH_URL = "/api/v2/crypto/trading/trading_pairs/"
HOLDINGS_PATH_URL = "/api/v2/crypto/trading/holdings/"
BEST_BID_ASK_PATH_URL = "/api/v2/crypto/marketdata/best_bid_ask/"
ORDERS_PATH_URL = "/api/v2/crypto/trading/orders/"  # GET lists orders, POST places one
CANCEL_ORDER_PATH_URL = "/api/v2/crypto/trading/orders/{id}/cancel/"  # with the exchange order id

# With one of these and the documented form of an error Robinhood says that it has not taken an order. No other error proves
# that, also not 429: nobody knows then whether the order exists.
PLACE_REFUSAL_STATUSES = (400, 401, 403, 404, 422)

# Seconds before and after the sending of an order in which the list is searched for it, if it is asked for alone.
ROBINHOOD_LOOKUP_WINDOW = 300
# Seconds that are read again at every poll for changed orders, for clocks that differ and changes that are listed late.
ROBINHOOD_UPDATE_OVERLAP = 60

# Any other word changes nothing. A failed order with fills has ended as a cancelled one: only its fills tell that.
ORDER_STATE = {
    "pending": OrderState.OPEN,
    "open": OrderState.OPEN,
    "partially_filled": OrderState.PARTIALLY_FILLED,
    "filled": OrderState.FILLED,
    "canceled": OrderState.CANCELED,
    "failed": OrderState.FAILED,
}

# An estimate, for what is not known yet. It is the standard rate of the lowest tier, 95 cents for 100 dollars. An order that
# rests gets it too: orders of this API pay the standard rate until the reduced one has come to all customers.
STANDARD_FEE = Decimal(95) / 10000
DEFAULT_FEES = TradeFeeSchema(maker_percent_fee_decimal=STANDARD_FEE, taker_percent_fee_decimal=STANDARD_FEE)

# Documented are 100 requests per minute for one account, in bursts 300. Each process has a throttler of its own, and none
# knows what another one uses. So one account has one bot, and the difference to 100 is for the balances that the API reads.
ONE_MINUTE = 60
ACCOUNT_POOL = "robinhood_account"
READ_POOL = "robinhood_reads"
PLACE_POOL = "robinhood_placing"  # the limit id for placing an order: its path is the one of a list, which is a read

# A cancel counts in the account pool only. Reads and placing together can take 60 of its 90, the rest is for cancels.
# The throttler does not follow a link of a link, so each limit names every pool that it counts in.
#
# The trading pairs have a lower limit of their own. A request for them that fails is sent again after half a second, and would
# soon take all reads. Then there would be no prices either, and no answer to the network check, which stops everything.
RATE_LIMITS = [
    RateLimit(limit_id=ACCOUNT_POOL, limit=90, time_interval=ONE_MINUTE),
    RateLimit(limit_id=READ_POOL, limit=40, time_interval=ONE_MINUTE,
              linked_limits=[LinkedLimitWeightPair(ACCOUNT_POOL)]),
    RateLimit(limit_id=PLACE_POOL, limit=20, time_interval=ONE_MINUTE,
              linked_limits=[LinkedLimitWeightPair(ACCOUNT_POOL)]),
    RateLimit(limit_id=CANCEL_ORDER_PATH_URL, limit=90, time_interval=ONE_MINUTE,
              linked_limits=[LinkedLimitWeightPair(ACCOUNT_POOL)]),
    *(RateLimit(limit_id=path_url, limit=limit, time_interval=ONE_MINUTE,
                linked_limits=[LinkedLimitWeightPair(READ_POOL), LinkedLimitWeightPair(ACCOUNT_POOL)])
      for path_url, limit in (
          (ACCOUNTS_PATH_URL, 40), (TRADING_PAIRS_PATH_URL, 15), (HOLDINGS_PATH_URL, 40), (BEST_BID_ASK_PATH_URL, 40),
          (ORDERS_PATH_URL, 40))),
]
