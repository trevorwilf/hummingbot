def load_signer_client_class():
    """The class of lighter-sdk that signs orders. The package is an optional extra, and the error says which one."""
    try:
        from lighter import SignerClient
    except ModuleNotFoundError as error:
        raise ModuleNotFoundError(
            f"The connectors for Lighter need the package lighter-sdk, which this installation does not have ({error}). "
            f"It is the optional extra 'lighter' of hummingbot, see extras_require in setup.py."
        ) from error
    return SignerClient
