#!/usr/bin/env python

from typing import NamedTuple


class CancellationResult(NamedTuple):
    order_id: str
    success: bool
    # Only for a result that is no success: the exchange has accepted the cancellation, but nobody knows yet whether the
    # order has ended. A connector that does not tell the two apart leaves it out.
    accepted: bool = False
