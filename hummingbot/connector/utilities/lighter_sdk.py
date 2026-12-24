from typing import Optional

CONNECTORS = ("lighter", "lighter_testnet", "lighter_perpetual", "lighter_perpetual_testnet")


def load_signer_client_class():
    """The class of lighter-sdk that signs orders. The package is an optional extra, and the error says which one."""
    try:
        from lighter import SignerClient
    except ModuleNotFoundError as error:
        raise ModuleNotFoundError(
            f"The connectors for Lighter need the package lighter-sdk, which this installation does not have ({error}). "
            f"It is the optional extra 'lighter' of hummingbot, see extras_require in setup.py. Version 1.1.2 needs an "
            f"older urllib3 than hummingbot allows, so pip refuses to install the two together."
        ) from error
    return SignerClient


def missing_sdk_message(connector_name: str) -> Optional[str]:
    """Why this connector cannot be used here, or None. A connector checks this itself, but only when it is created,
    which needs its keys. This answers before there are any."""
    if connector_name in CONNECTORS:
        try:
            load_signer_client_class()
        except ModuleNotFoundError as error:
            return str(error)
    return None
