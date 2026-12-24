from typing import Optional

CONNECTORS = ("lighter", "lighter_testnet", "lighter_perpetual", "lighter_perpetual_testnet")


def load_signer_client_class():
    """The class of lighter-sdk that signs orders. The package is an optional extra, and the error says which one.

    It raises nothing but an ImportError. A package that is not there keeps the type ModuleNotFoundError, for which
    TradingPairFetcher skips a connector without a word."""
    try:
        from lighter import SignerClient
    except ModuleNotFoundError as error:
        raise ModuleNotFoundError(
            f"The connectors for Lighter need the package lighter-sdk, which this installation does not have ({error}). "
            f"It is the optional extra 'lighter' of hummingbot, see extras_require in setup.py. Version 1.1.2 needs an "
            f"older urllib3 than hummingbot allows, so pip refuses to install the two together."
        ) from error
    except Exception as error:
        # A damaged file of the package can raise anything: a SyntaxError, an ImportError, an OSError of its library.
        raise ImportError(
            f"The connectors for Lighter need the package lighter-sdk, which is installed here but cannot be loaded "
            f"({type(error).__name__}: {error}). Repair the package, or remove it if you do not use Lighter."
        ) from error
    return SignerClient


def missing_sdk_message(connector_name: str) -> Optional[str]:
    """Why this connector cannot be used here, or None. A connector checks this itself, but only when it is created,
    which needs its keys. This answers before there are any. It never raises, because the balances of all exchanges are
    fetched together, and one that raises would take the others with it."""
    if connector_name in CONNECTORS:
        try:
            load_signer_client_class()
        except ImportError as error:
            return str(error)
    return None
