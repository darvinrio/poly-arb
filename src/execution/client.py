"""The venue-agnostic execution seam: the client protocol and its error boundary.

Two failure types share this boundary, and the difference is the whole point.
:class:`ExecutionRejection` means a client refused the request *before* handing
anything to the transport: nothing was signed away and nothing was sent, so no
quantity can have been bought. :class:`ExecutionError` is raised for everything
that fails after a request may have left the process — transport failures,
non-200 responses and top-level ``{"status": "err"}`` payloads — so its outcome
is unknown. They are separate types, not one hierarchy, because a caller that
holds quantity on a rejection invents a position no venue ever filled.

``ExecutionError`` carries the offending order's client order id when one
exists, because an ambiguous timed-out place is only recoverable via
``cancel_by_cloid``; the protocol itself never retries. Client-order-id cancels
are an optional capability, declared separately by :class:`CloidCancellable`,
since only venues that let the caller choose a cloid can support them. Post-hoc
order resolution is the same kind of optional seam, declared by
:class:`OrderResolvable`, because only venues with an order-status read can
answer it.
Account-level USDC balances and held positions are not that kind of capability:
every execution client must answer :meth:`ExecutionClient.available_balance` and
:meth:`ExecutionClient.open_positions`, because an armed run refuses to trade a
venue whose balance or inventory it cannot read. Seeing the *whole* account is a
separate optional seam, declared by :class:`AccountPositions`, because only some
venues can report every instrument the account holds rather than just the ones
the run configured.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Protocol, runtime_checkable

from src.execution.models import CancelResult, ExecutionVenue, OrderResult, StandardOrder


class ExecutionError(Exception):
    """A place or cancel may have reached the venue and its outcome is unknown.

    Covers transport failures, non-200 responses and top-level
    ``{"status": "err"}`` payloads (bad signature, rate limit). When the failure
    belongs to a place, ``client_order_id`` holds the cloid that was sent (or
    generated) so an ambiguous submission can be reconciled or cancelled. A
    request the client itself refused before transmission raises
    :class:`ExecutionRejection` instead, never this.
    """

    def __init__(self, message: str, client_order_id: str | None = None) -> None:
        """Build the error, attaching the offending order's client order id.

        Args:
            message: Human-readable failure description.
            client_order_id: Cloid of the order the failure belongs to, if any.
        """
        super().__init__(message)
        self.client_order_id = client_order_id


class ExecutionRejection(Exception):
    """A venue client refused a request before anything reached the transport.

    Raised only from a client's conversion step: an unsupported venue, an
    unknown time-in-force, an asset id the venue cannot parse, a size or price
    off the venue's grid, or a notional below the venue's minimum. The refusal
    happens while the request is being signed, so nothing was transmitted and no
    fill is possible: a caller may report the leg as an outright failure and
    hold nothing for it.

    This is deliberately a sibling of :class:`ExecutionError`, never a subclass.
    ``ExecutionError`` means the request may have left the process and its
    outcome is unknown; the two outcomes must never be confused, so a handler
    that decides whether quantity may exist must catch this type first.
    """


class ExecutionClient(Protocol):
    """Venue-agnostic order execution seam.

    Implementations own their transport (one lazily created long-lived client)
    and are used as an async context manager or explicitly closed with
    :meth:`aclose`. No method retries: a place is attempted exactly once. Every
    implementation reports its venue's account-level trading balance as well:
    an armed run refuses to trade a venue whose balance it cannot read, so
    :meth:`available_balance` is a duty of this seam, not an optional capability.
    The same holds for held inventory: :meth:`open_positions` is how an armed run
    proves every configured instrument is flat before it starts.
    """

    async def place_order(self, order: StandardOrder) -> OrderResult:
        """Validate, sign and submit one limit order.

        Args:
            order: The standardized order to place.

        Returns:
            The per-order result: resting, filled or rejected.

        Raises:
            ExecutionRejection: If the client refused the order before any
                transmission — off grid, unsupported venue, malformed asset id
                or an unsupported time-in-force. Nothing can have filled.
            ExecutionError: On transport failure, a non-200 response or a
                top-level ``{"status": "err"}`` payload, i.e. once the order may
                have reached the venue.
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

    async def open_positions(self, asset_ids: Sequence[str]) -> Mapping[str, Decimal]:
        """Return the account's held quantity for every requested instrument.

        The answer covers exactly the requested venue-native assets — every key
        is present, with ``0`` when the account holds none — so an armed run can
        require a flat account before it trades and can refuse a venue whose
        inventory it cannot see. The value is the venue's own held quantity, read
        fresh on every call and never cached inside the client.

        Args:
            asset_ids: Venue-native instrument ids (Polymarket ERC-1155 token id
                or Hyperliquid outcome coin) to report.

        Returns:
            Held quantity per requested asset, with ``0`` for a flat position.
            Every requested asset is present exactly once.

        Raises:
            ExecutionError: On transport failure, a non-200 response, a
                non-JSON body, a malformed payload or any requested asset the
                venue's answer cannot establish.
        """
        ...

    async def aclose(self) -> None:
        """Close the underlying transport, releasing its connections."""
        ...


@runtime_checkable
class AccountPositions(Protocol):
    """Optional seam for venues that can report the account's whole inventory.

    Declared separately from :class:`ExecutionClient` because only some venues
    expose an account-wide position read. An armed run uses it to refuse a
    non-flat account as a whole, rather than only the instruments its config
    happens to name: inventory the run did not expect is still inventory the
    venues would let it trade over.
    """

    async def all_positions(self) -> Mapping[str, Decimal]:
        """Return every nonzero non-USDC instrument the account holds.

        The answer is the venue's own inventory view, read fresh on every call
        and never cached inside the client, keyed by the venue-native instrument
        id. ``USDC`` is excluded because it is the trading balance, not a held
        outcome. An instrument with no holding is absent rather than present as
        zero, so an empty mapping means the venue reports a flat account.

        Returns:
            Held quantity per nonzero venue-native instrument.

        Raises:
            ExecutionError: On transport failure, a non-200 response, a
                non-JSON body or a malformed payload.
        """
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
class OrderResolvable(Protocol):
    """Optional seam for venues with a post-hoc order-status read.

    Only venues that can answer "what happened to the order I already sent" by
    order id implement this. Hyperliquid's IOC resolves synchronously inside
    :meth:`ExecutionClient.place_order`, so it does not need the seam; a venue
    without it is left untouched by the resolution step, and its unresolved legs
    stay held conservatively.
    """

    async def resolve_order(self, oid: str) -> OrderResult:
        """Read one submitted order's current state from the venue.

        The answer is the venue's own view, so a status the submission reply could
        not establish — Polymarket's ``delayed`` — is authoritative once it
        resolves. An order still live at the exchange is reported ``resting``; the
        caller decides how long to keep looking.

        Args:
            oid: Venue order id returned when the order was placed, as text.

        Returns:
            The order's current per-order result, carrying its own fill size and
            average price when the venue reports them.

        Raises:
            ExecutionError: On transport failure, a non-200 response, an auth
                rejection or a malformed status body.
        """
        ...
