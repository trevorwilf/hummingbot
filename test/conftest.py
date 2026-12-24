"""Makes aioresponses, the stand-in for web requests, work with aiohttp 3.14.

aioresponses 0.7.9 builds its answers without the argument `stream_writer`, which aiohttp 3.14 requires. It also hands
them a connection that cannot pause, which fails for an answer above 64 KiB. With an older aiohttp nothing is changed.
"""
import inspect
from unittest.mock import Mock

from aiohttp import StreamReader
from aioresponses import core

if "stream_writer" in inspect.signature(core.ClientResponse.__init__).parameters:

    class _ClientResponse(core.ClientResponse):
        def __init__(self, *args, **kwargs):
            kwargs.setdefault("stream_writer", Mock(output_size=0))
            super().__init__(*args, **kwargs)

    def _stream_reader_factory(loop=None):
        return StreamReader(Mock(_reading_paused=False), limit=2 ** 16, loop=loop)

    core.ClientResponse = _ClientResponse
    core.stream_reader_factory = _stream_reader_factory
