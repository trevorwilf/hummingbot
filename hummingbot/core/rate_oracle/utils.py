from decimal import Decimal
from operator import mul, truediv
from typing import Callable, Dict, Iterator, Optional

from hummingbot.connector.utils import combine_to_hb_trading_pair, split_hb_trading_pair, validate_trading_pair

# Symbols treated as interchangeable with USDT for rate-oracle lookups. Exchanges
# quote almost exclusively against USDT, so a balance denominated in USD (e.g.
# perpetual collateral) is priced using the USDT markets that exchanges list.
# This default is overridden at startup from the ``global_token`` client config.
USD_EQUIVALENT_TOKENS = ["USD"]


def normalize_token_symbol(token_symbol: str) -> str:
    """
    Maps USD-equivalent symbols to USDT so that, for example, USD and USDT
    resolve to the same conversion rate.
    """
    if token_symbol in USD_EQUIVALENT_TOKENS:
        return "USDT"
    return token_symbol


def usable_rate(rate: Optional[Decimal]) -> Optional[Decimal]:
    """
    Returns the rate when it is finite and positive, and None for anything else.
    The finite check comes first because comparing NaN raises an error.
    """
    return rate if rate is not None and rate.is_finite() and rate > Decimal("0") else None


def combined_rate(operation: Callable[[Decimal, Decimal], Decimal],
                  first: Optional[Decimal],
                  second: Optional[Decimal]) -> Optional[Decimal]:
    """
    Returns the result of a multiplication or division of two rates, or None when one of them or the result is not
    usable. The result of two usable rates can still overflow or be rounded to zero.
    """
    if usable_rate(first) is None or usable_rate(second) is None:
        return None
    try:
        return usable_rate(operation(first, second))
    except ArithmeticError:
        return None


def _route_rates(prices: Dict[str, Decimal], pair: str, usd_equivalence: bool = True) -> Iterator[Optional[Decimal]]:
    """
    Yields the rate of each route for the pair in order of preference, and None for a route that is not usable.
    Without usd_equivalence it leaves out every route that takes a USD-equivalent token for USDT.
    """
    direct_rate = usable_rate(prices.get(pair))
    if not validate_trading_pair(pair):
        # A token symbol can hold a hyphen of its own. Such a pair does not split into two tokens, so its own stored
        # price is its only route.
        yield direct_rate
        return
    base, quote = split_hb_trading_pair(trading_pair=pair)
    # A token is worth one of itself, whatever is stored.
    if base == quote:
        yield Decimal("1")
        return
    # A real market of the pair itself, in either direction, comes before the USDT market that stands in for it.
    yield direct_rate
    yield combined_rate(truediv, Decimal("1"), prices.get(combine_to_hb_trading_pair(base=quote, quote=base)))
    normalized_tokens = normalize_token_symbol(base), normalize_token_symbol(quote)
    if normalized_tokens != (base, quote) and not usd_equivalence:
        return
    base, quote = normalized_tokens
    if base == quote:
        yield Decimal("1")
        return
    # Re-check the pair after normalizing (e.g. HYPE-USD -> HYPE-USDT) before attempting path-bridging lookups.
    yield usable_rate(prices.get(combine_to_hb_trading_pair(base=base, quote=quote)))
    yield combined_rate(truediv, Decimal("1"), prices.get(combine_to_hb_trading_pair(base=quote, quote=base)))
    # Some sources pass symbols with a hyphen on as they are. Such a stored pair is no bridge for this base and must
    # not end the search with an error.
    base_prices = {k: v for k, v in prices.items() if k.startswith(f"{base}-") and validate_trading_pair(k)}
    for base_pair, proxy_price in base_prices.items():
        link_quote = split_hb_trading_pair(base_pair)[1]
        link_price = prices.get(combine_to_hb_trading_pair(base=link_quote, quote=quote))
        yield combined_rate(mul, proxy_price, link_price)
        common_denom_price = prices.get(combine_to_hb_trading_pair(base=quote, quote=link_quote))
        yield combined_rate(truediv, proxy_price, common_denom_price)


def find_rate(prices: Dict[str, Decimal], pair: str, usd_equivalence: bool = True) -> Optional[Decimal]:
    '''
    Finds exchange rate for a given trading pair from a dictionary of prices.
    Returns a finite, positive rate, or None when no usable route exists; it never returns zero for
    "not available". A price that is zero, negative, NaN or infinite is treated as missing on every leg,
    and the search goes on to the next route. Callers must handle None explicitly.
    A caller that has another source of real prices passes usd_equivalence=False to ask that source before
    it takes a USD-equivalent token for USDT.
    '''
    return next((rate for rate in _route_rates(prices, pair, usd_equivalence) if rate is not None), None)


def find_inverted_rate(prices: Dict[str, Decimal], pair: str) -> Optional[Decimal]:
    """
    Finds the rate of a pair of two tokens through the routes of its reverse pair. A route whose rate cannot be
    inverted is not usable, and the search goes on to the next one.
    """
    base, quote = split_hb_trading_pair(trading_pair=pair)
    reverse_rates = _route_rates(prices, combine_to_hb_trading_pair(base=quote, quote=base))
    inverted_rates = (combined_rate(truediv, Decimal("1"), rate) for rate in reverse_rates)
    return next((rate for rate in inverted_rates if rate is not None), None)
