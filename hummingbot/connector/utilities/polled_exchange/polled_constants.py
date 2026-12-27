"""What all exchanges that are only asked have in common. Times are in seconds."""
from decimal import Decimal

# The exchange order id of an order whose placing had no clear outcome. The recorder knows this text. No order is ever
# looked up by it.
UNKNOWN_EXCHANGE_ORDER_ID = "UNKNOWN"

PLACE_ORDER_TIMEOUT = 15.0
CANCEL_REQUEST_TIMEOUT = 15.0
QUOTE_REQUEST_TIMEOUT = 5.0

QUOTE_POLL_INTERVAL = 5.0
ORDER_POLL_INTERVAL = 10.0
BALANCE_POLL_INTERVAL = 30.0
RULES_POLL_INTERVAL = 1800.0

# An older price counts as no price: three missed polls.
PRICE_MAX_AGE = 15.0

MISSING_ORDER_WARNING_INTERVAL = 300.0
MISSING_ORDER_MIN_MISSES = 3
MISSING_ORDER_MIN_SECONDS = 300.0
MISSING_ORDER_CHECK_INTERVAL = 150.0

MIN_AMOUNT_STEP = Decimal("0.00000001")

# The amount in a book that is made of the best prices only. A placeholder, never a size on offer.
BEST_PRICES_LEVEL_AMOUNT = Decimal("1")

NO_CLIENT_ID_MARKER = "no-client-id:"
