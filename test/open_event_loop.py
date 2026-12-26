"""A pytest plugin for test/run_in_parts.py: gives a test an open event loop if there is none.

Some old tests rely on the loop that an earlier test has left open in the main thread. When the tests run in several
processes, that earlier test can be in another one. Nothing changes for a test that makes its own loop.
"""
import asyncio
import warnings

import pytest


def _open_one_if_there_is_none():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            is_closed = asyncio.get_event_loop().is_closed()
        except RuntimeError:
            is_closed = True
    if is_closed:
        asyncio.set_event_loop(asyncio.new_event_loop())


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    _open_one_if_there_is_none()


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_call(item):
    _open_one_if_there_is_none()
    return (yield)
