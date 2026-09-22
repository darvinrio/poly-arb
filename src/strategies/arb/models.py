"""Arb detection event models: the fired signal and its per-leg stamps.

An ``ArbSignal`` is published on the bus by ``ArbDetectService`` when a pair's
long condition fires at top of book. Each ``SignalLeg`` snapshots the leg's
side of the trade from the book that triggered detection and carries that
book's transport stamps, so downstream stages (parquet, telegram, execution)
can judge freshness per leg without any staleness logic in the detector.
"""

from decimal import Decimal
from typing import Literal

from msgspec import Struct

from src.common.models import Venue


class SignalLeg(Struct, frozen=True):
    """One leg of a fired arb signal, priced from the leg's latest book top.

    ``price``/``size`` are the top-of-book ask and its size in the standardized
    0..1 USDC scale; ``weight`` is the leg's weight in the pair sum.
    ``timestamp_ms`` (exchange) and ``received_ts_ms`` (arrival) are copied
    from the leg's triggering book.
    """

    venue: Venue
    asset_id: str
    weight: Decimal
    price: Decimal
    size: Decimal
    timestamp_ms: int
    received_ts_ms: int


class ArbSignal(Struct, frozen=True):
    """A fired arb signal: the long condition met at top of book.

    ``cost`` is ``Σ(weight_i × ask_i)`` at detection; the pair fired because
    ``cost < target − edge``. ``size`` is the tradeable pair size
    ``min_i(size_i / weight_i)`` (uncapped; ``max_size`` is left to the
    execution stage). ``detected_ts_ms`` is the local epoch-millisecond stamp
    taken when the condition was detected.
    """

    pair_id: int
    condition: Literal["long"]
    target: Decimal
    cost: Decimal
    edge: Decimal
    size: Decimal
    legs: list[SignalLeg]
    detected_ts_ms: int
