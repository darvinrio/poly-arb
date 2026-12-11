"""The venue-agnostic execution seam: the client protocol and its error boundary."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Protocol, runtime_checkable

from src.execution.models import CancelResult, ExecutionVenue, OrderResult, StandardOrder


class ExecutionError(Exception):
    """A place or cancel may have reached the venue and its outcome is unknown."""

    def __init__(self, message: str, client_order_id: str | None = None) -> None:
        """Build the error, attaching the offending order's client order id."""
        super().__init__(message)
        self.client_order_id = client_order_id


class ExecutionRejection(Exception):
    """Refused before transmission; catch before ExecutionError."""


class ExecutionClient(Protocol):
    """Venue-agnostic order execution seam. Never retry a place."""

    async def place_order(self, order: StandardOrder) -> OrderResult:
        """Validate, sign and submit one limit order."""
        ...

    async def cancel(self, venue: ExecutionVenue, asset_id: str, oid: int | str) -> CancelResult:
        """Cancel one resting order by its venue order id."""
        ...

    async def available_balance(self) -> Decimal:
        """Return the account-level USDC balance unencumbered for trading."""
        ...

    async def open_positions(self, asset_ids: Sequence[str]) -> Mapping[str, Decimal]:
        """Return the account's held quantity for every requested instrument."""
        ...

    async def aclose(self) -> None:
        """Close the underlying transport, releasing its connections."""
        ...


@runtime_checkable
class AccountPositions(Protocol):
    """Optional seam for venues that can report the account's whole inventory."""

    async def all_positions(self) -> Mapping[str, Decimal]:
        """Return every nonzero non-USDC instrument the account holds."""
        ...


class CloidCancellable(Protocol):
    """Optional seam for venues whose clients let the caller choose a cloid."""

    async def cancel_by_cloid(
        self, venue: ExecutionVenue, asset_id: str, cloid: str
    ) -> CancelResult:
        """Cancel one order by its client order id."""
        ...


@runtime_checkable
class OrderResolvable(Protocol):
    """Optional seam for venues with a post-hoc order-status read."""

    async def resolve_order(self, oid: str) -> OrderResult:
        """Read one submitted order's current state from the venue."""
        ...
