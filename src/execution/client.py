"""The venue-agnostic execution seam: the client protocol and its error boundary.

``ExecutionError`` is raised for everything that fails before a venue returns a
per-order result — transport failures, non-200 responses and top-level
``{"status": "err"}`` payloads. It carries the offending order's client order id
when one exists, because an ambiguous timed-out place is only recoverable via
``cancel_by_cloid``; the protocol itself never retries. Client-order-id cancels
are an optional capability, declared separately by :class:`CloidCancellable`,
since only venues that let the caller choose a cloid can support them.
Account-level USDC balances are not that kind of capability: every execution
client must answer :meth:`ExecutionClient.available_balance`, because an armed
run refuses to trade a venue whose balance it cannot read.
"""

from decimal import Decimal
from typing import Protocol, runtime_checkable

from src.execution.models import CancelResult, ExecutionVenue, OrderResult, StandardOrder


class ExecutionError(Exception):
    """A place or cancel failed before a venue per-order result could be produced.

    Covers transport failures, non-200 responses and top-level
    ``{"status": "err"}`` payloads (bad signature, rate limit). When the failure
    belongs to a place, ``client_order_id`` holds the cloid that was sent (or
    generated) so an ambiguous submission can be reconciled or cancelled.
    """

    def __init__(self, message: str, client_order_id: str | None = None) -> None:
        """Build the error, attaching the offending order's client order id.

        Args:
            message: Human-readable failure description.
            client_order_id: Cloid of the order the failure belongs to, if any.
        """
        super().__init__(message)
        self.client_order_id = client_order_id


class ExecutionClient(Protocol):
    """Venue-agnostic order execution seam.

    Implementations own their transport (one lazily created long-lived client)
    and are used as an async context manager or explicitly closed with
    :meth:`aclose`. No method retries: a place is attempted exactly once. Every
    implementation reports its venue's account-level trading balance as well:
    an armed run refuses to trade a venue whose balance it cannot read, so
    :meth:`available_balance` is a duty of this seam, not an optional capability.
    """

    async def place_order(self, order: StandardOrder) -> OrderResult:
        """Validate, sign and submit one limit order.

        Args:
            order: The standardized order to place.

        Returns:
            The per-order result: resting, filled or rejected.

        Raises:
            ExecutionError: On transport failure, a non-200 response or a
                top-level ``{"status": "err"}`` payload.
        """
        ...

    async def cancel(self, venue: ExecutionVenue, asset_id: str, oid: int | str) -> CancelResult:
        """Cancel one resting order by its venue order id.

        Args:
            venue: Venue the order lives on.
            asset_id: Venue-native instrument string the order was placed on.
            oid: Venue order id returned when the order was placed — an ``int``
                on Hyperliquid, a ``0x`` + 64-hex hash on Polymarket.

        Returns:
            The cancel result; a missing order is an ``error`` result, not a
            failure, since cancels are idempotent.

        Raises:
            ExecutionError: On transport failure, a non-200 response or a
                top-level ``{"status": "err"}`` payload, or if the oid form does
                not match the venue's.
        """
        ...

    async def available_balance(self) -> Decimal:
        """Return the account-level USDC balance unencumbered for trading.

        Returns:
            The venue's own withdrawable/available USDC as an exact
            :class:`~decimal.Decimal`, re-read from the venue on every call —
            the value is never cached inside the client.

        Raises:
            ExecutionError: On transport failure, a non-200 response, a
                non-JSON body or a malformed balance payload.
        """
        ...

    async def aclose(self) -> None:
        """Close the underlying transport, releasing its connections."""
        ...


class CloidCancellable(Protocol):
    """Optional seam for venues whose clients let the caller choose a cloid.

    Declared separately from :class:`ExecutionClient` because only venues with a
    caller-supplied cloid can support cancel-by-cloid, the safe recovery path
    for an ambiguous timed-out place. Polymarket assigns a deterministic order
    hash instead, so it does not implement this.
    """

    async def cancel_by_cloid(
        self, venue: ExecutionVenue, asset_id: str, cloid: str
    ) -> CancelResult:
        """Cancel one order by its client order id.

        This is the safe recovery path for an ambiguous timed-out place: it
        proves whether the order exists without resubmitting it.

        Args:
            venue: Venue the order lives on.
            asset_id: Venue-native instrument string the order was placed on.
            cloid: Client order id (``0x`` + 32 hex) assigned at placement.

        Returns:
            The cancel result; a missing order is an ``error`` result, not a
            failure, since cancels are idempotent.

        Raises:
            ExecutionError: On transport failure, a non-200 response or a
                top-level ``{"status": "err"}`` payload.
        """
        ...


@runtime_checkable
class BalanceQuery(Protocol):
    """Optional seam for venues that expose an account-level trading balance.

    Declared separately from :class:`ExecutionClient` because not every venue
    offers a readable USDC balance, and callers — the armed-run balance gate —
    must probe for the capability instead of assuming it; the protocol is
    runtime-checkable so ``isinstance`` is that probe. A returned value is
    the venue's own account-level USDC number unencumbered for trading; no
    per-asset or margin arithmetic belongs behind this seam.
    """

    async def available_balance(self) -> Decimal:
        """Return the account-level USDC balance unencumbered for trading.

        Returns:
            The venue's own withdrawable/available USDC as an exact
            :class:`~decimal.Decimal`, re-read from the venue on every call —
            the value is never cached inside the client.

        Raises:
            ExecutionError: On transport failure, a non-200 response, a
                non-JSON body or a malformed balance payload.
        """
        ...
