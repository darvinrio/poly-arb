"""Arb detection event models: the fired signal and its per-leg stamps."""

from decimal import Decimal
from typing import Literal

from msgspec import Struct

from src.common.models import Venue


class SignalLeg(Struct, frozen=True):
    """One leg of a fired arb signal, priced from the leg's latest book top."""

    venue: Venue
    asset_id: str
    weight: Decimal
    price: Decimal
    size: Decimal
    timestamp_ms: int
    received_ts_ms: int


class ArbSignal(Struct, frozen=True):
    """A fired arb signal: the long condition met at top of book."""

    pair_id: int
    condition: Literal["long"]
    target: Decimal
    cost: Decimal
    edge: Decimal
    size: Decimal
    legs: list[SignalLeg]
    detected_ts_ms: int
