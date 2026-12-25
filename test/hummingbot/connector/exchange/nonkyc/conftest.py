"""
NonKYC connector test configuration.

The four modules named below are marked as live_api because they hit real endpoints.
test_nonkyc_live_api.py also uses custom result() counters instead of pytest assertions.
They are excluded from the default CI lane.
"""
import pytest

LIVE_MODULES = (
    "test_nonkyc_live_api",
    "test_nonkyc_live_connector_smoke",
    "test_nonkyc_private_connector_smoke",
    "test_nonkyc_public_connector_smoke",
)


def pytest_collection_modifyitems(config, items):
    """Auto-mark the tests of the live and smoke modules as live_api."""
    for item in items:
        if any(module in item.nodeid for module in LIVE_MODULES):
            item.add_marker(pytest.mark.live_api)
