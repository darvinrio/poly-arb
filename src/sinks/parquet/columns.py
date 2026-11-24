"""Flat typed column buffers compiled from msgspec event models.

The parquet sink buffers every event as flat typed columns. A naive
``list[dict]`` row costs a Python object per struct and a 104-byte ``Decimal``
per level (~34 KB for one ``Book`` row); this module compiles the model's
``msgspec.inspect`` type into a column plan instead: one flat typed buffer per
leaf field, so a buffered row is a handful of array appends instead of a nested
object graph.

Buffered representations:

- ``Decimal`` -> ``array('q')`` of ``value x 1_000_000``, rebuilt exactly as
  Arrow ``decimal128(18, 6)`` at assembly (no float round trip).
- ``Int`` -> ``array('q')``; ``Bool`` -> ``bytearray``.
- ``String``/``Literal`` -> list of string references.
- ``List`` -> child buffer plus a cumulative int32 offset per row.
- ``Struct`` -> one child buffer per field.
- ``(bids, asks)`` tuple -> the existing struct convention, two list buffers.
- ``Optional`` -> value buffer plus a per-row validity bytearray.

Arrow is used only as an array assembler at flush time; nothing is retained as
Arrow between flushes. ``numpy`` is used for the decimal sign extension and for
bool/validity bit packing, never in the append loop.
"""

import sys
from array import array
from collections.abc import Callable, Sequence
from decimal import Decimal
from typing import Protocol, cast

import msgspec
import msgspec.inspect as ins
import numpy as np
import polars as pl
import pyarrow as pa

from src.sinks.parquet.schema import polars_schema

DECIMAL_SCALE: int = 1_000_000
"""int64 storage scale matching the sink's ``Decimal(18, 6)`` dtype."""

DECIMAL_QUANTUM: Decimal = Decimal("0.000001")
"""Quantum matching the sink's 6dp scale."""

ARROW_DECIMAL: pa.Decimal128Type = pa.decimal128(18, 6)
"""Arrow dtype matching the on-disk Decimal(18, 6) contract."""

INT64_MAX: int = 2**63 - 1
"""Largest scaled decimal representable in the int64 staging array."""

INT64_MIN: int = -(2**63)
"""Smallest scaled decimal representable in the int64 staging array."""


class ColumnBuffer(Protocol):
    """Mutable flat buffer for one leaf column or one nested column."""

    def append(self, value: object) -> None:
        """Append one row's value, using ``None`` for nulls."""

    def length(self) -> int:
        """Return the number of top-level entries buffered so far."""

    def arrow(self) -> pa.Array:
        """Assemble the buffered entries into an Arrow array."""

    def nbytes(self) -> int:
        """Return the resident bytes retained by this buffer."""


type BufferFactory = Callable[[], ColumnBuffer]
"""Callable creating a fresh buffer; one instance per partition."""


def _scale(value: Decimal) -> int:
    """Quantize a decimal to 6dp and scale it to an integer.

    Args:
        value: Decimal field value from an event.

    Returns:
        The value quantized to 6dp and multiplied by ``DECIMAL_SCALE``.

    Raises:
        OverflowError: If the scaled value does not fit in int64.
    """
    scaled = int(value.quantize(DECIMAL_QUANTUM).scaleb(6))
    if not INT64_MIN <= scaled <= INT64_MAX:
        raise OverflowError(f"scaled decimal outside int64: {value}")
    return scaled


def _null_mask(valid: bytearray, nulls: int) -> pa.Array | None:
    """Build an Arrow null mask for list and struct arrays.

    Args:
        valid: One byte per entry, ``1`` for valid and ``0`` for null.
        nulls: Number of null entries, used to skip mask construction.

    Returns:
        A boolean Arrow array with ``True`` for null entries, or None when no
        entry is null.
    """
    if not nulls:
        return None
    invalid = np.frombuffer(bytes(valid), dtype=np.uint8) == 0
    return pa.array(invalid, type=pa.bool_())


def _validity(valid: bytearray, nulls: int) -> pa.Buffer | None:
    """Build an Arrow validity bitmap for fixed-size arrays.

    Args:
        valid: One byte per entry, ``1`` for valid and ``0`` for null.
        nulls: Number of null entries, used to skip bitmap construction.

    Returns:
        A bit-packed validity buffer, or None when no entry is null.
    """
    if not nulls:
        return None
    packed = pa.array(np.frombuffer(bytes(valid), dtype=np.uint8) != 0, type=pa.bool_())
    return packed.buffers()[1]


def _decimal_arrow(values: array[int], valid: bytearray, nulls: int) -> pa.Array:
    """Wrap scaled int64 values as a little-endian Arrow decimal128 array.

    Each int64 is sign-extended to 128 bits in a numpy staging buffer: the low
    word is the value and the high word is ``0`` or ``-1``. Arrow then views the
    raw bytes as ``Decimal(18, 6)`` with no float round trip.

    Args:
        values: Scaled decimal values buffered as int64.
        valid: One validity byte per value.
        nulls: Number of null values.

    Returns:
        Arrow decimal128 array with dtype ``ARROW_DECIMAL``.

    Raises:
        RuntimeError: If the host is not little-endian.
    """
    if sys.byteorder != "little":
        raise RuntimeError("decimal codec assumes a little-endian host")
    if not values:
        return pa.array([], type=ARROW_DECIMAL)
    source = np.frombuffer(values, dtype="<i8")
    words = np.empty((source.shape[0], 2), dtype="<i8")
    words[:, 0] = source
    words[:, 1] = source >> 63
    buffer = pa.py_buffer(words.view(np.uint8).reshape(-1))
    return pa.Array.from_buffers(
        ARROW_DECIMAL,
        len(values),
        [_validity(valid, nulls), buffer],
        null_count=nulls,
    )


class _DecimalBuffer:
    """Decimal column buffered as scaled int64 with a validity bytearray."""

    def __init__(self) -> None:
        """Create an empty value and validity buffer."""
        self.values: array[int] = array("q")
        """Scaled values, one per row."""
        self.valid: bytearray = bytearray()
        """One validity byte per row, ``1`` for valid."""
        self.nulls: int = 0
        """Number of null rows."""

    def append(self, value: object) -> None:
        """Append one decimal value or null.

        Args:
            value: Decimal field value, or None.

        Raises:
            TypeError: If the value is neither a Decimal nor None.
        """
        if value is None:
            self.values.append(0)
            self.valid.append(0)
            self.nulls += 1
            return
        if not isinstance(value, Decimal):
            raise TypeError(f"expected Decimal, got {type(value)}")
        self.values.append(_scale(value))
        self.valid.append(1)

    def length(self) -> int:
        """Return the number of buffered rows."""
        return len(self.values)

    def arrow(self) -> pa.Array:
        """Assemble the buffered rows as a decimal128 array."""
        return _decimal_arrow(self.values, self.valid, self.nulls)

    def nbytes(self) -> int:
        """Return the resident bytes of the value and validity buffers."""
        return sys.getsizeof(self) + sys.getsizeof(self.values) + sys.getsizeof(self.valid)


class _IntBuffer:
    """Int64 column buffered as a signed array with a validity bytearray."""

    def __init__(self) -> None:
        """Create an empty value and validity buffer."""
        self.values: array[int] = array("q")
        """Values, one per row."""
        self.valid: bytearray = bytearray()
        """One validity byte per row, ``1`` for valid."""
        self.nulls: int = 0
        """Number of null rows."""

    def append(self, value: object) -> None:
        """Append one int value or null.

        Args:
            value: Int field value, or None.

        Raises:
            TypeError: If the value is neither an int nor None.
        """
        if value is None:
            self.values.append(0)
            self.valid.append(0)
            self.nulls += 1
            return
        if not isinstance(value, int):
            raise TypeError(f"expected int, got {type(value)}")
        self.values.append(value)
        self.valid.append(1)

    def length(self) -> int:
        """Return the number of buffered rows."""
        return len(self.values)

    def arrow(self) -> pa.Array:
        """Assemble the buffered rows as an int64 array."""
        if not self.values:
            return pa.array([], type=pa.int64())
        return pa.Array.from_buffers(
            pa.int64(),
            len(self.values),
            [_validity(self.valid, self.nulls), pa.py_buffer(self.values)],
            null_count=self.nulls,
        )

    def nbytes(self) -> int:
        """Return the resident bytes of the value and validity buffers."""
        return sys.getsizeof(self) + sys.getsizeof(self.values) + sys.getsizeof(self.valid)


class _BoolBuffer:
    """Boolean column buffered one byte per row with a validity bytearray."""

    def __init__(self) -> None:
        """Create an empty value and validity buffer."""
        self.values: bytearray = bytearray()
        """One byte per row, ``1`` for true."""
        self.valid: bytearray = bytearray()
        """One validity byte per row, ``1`` for valid."""
        self.nulls: int = 0
        """Number of null rows."""

    def append(self, value: object) -> None:
        """Append one bool value or null.

        Args:
            value: Bool field value, or None.

        Raises:
            TypeError: If the value is neither a bool nor None.
        """
        if value is None:
            self.values.append(0)
            self.valid.append(0)
            self.nulls += 1
            return
        if not isinstance(value, bool):
            raise TypeError(f"expected bool, got {type(value)}")
        self.values.append(1 if value else 0)
        self.valid.append(1)

    def length(self) -> int:
        """Return the number of buffered rows."""
        return len(self.values)

    def arrow(self) -> pa.Array:
        """Assemble the buffered rows as a bit-packed bool array."""
        if not self.values:
            return pa.array([], type=pa.bool_())
        packed = pa.array(np.frombuffer(bytes(self.values), dtype=np.uint8) != 0, type=pa.bool_())
        return pa.Array.from_buffers(
            pa.bool_(),
            len(self.values),
            [_validity(self.valid, self.nulls), packed.buffers()[1]],
            null_count=self.nulls,
        )

    def nbytes(self) -> int:
        """Return the resident bytes of the value and validity buffers."""
        return sys.getsizeof(self) + sys.getsizeof(self.values) + sys.getsizeof(self.valid)


class _StrBuffer:
    """String column buffered as a list of event string references."""

    def __init__(self) -> None:
        """Create an empty string list."""
        self.values: list[str | None] = []
        """One value per row; None for null rows."""

    def append(self, value: object) -> None:
        """Append one string value or null.

        Args:
            value: String field value, or None.

        Raises:
            TypeError: If the value is neither a string nor None.
        """
        if value is None:
            self.values.append(None)
            return
        if not isinstance(value, str):
            raise TypeError(f"expected str, got {type(value)}")
        self.values.append(value)

    def length(self) -> int:
        """Return the number of buffered rows."""
        return len(self.values)

    def arrow(self) -> pa.Array:
        """Assemble the buffered rows as a string array."""
        return pa.array(self.values, type=pa.string())

    def nbytes(self) -> int:
        """Return the resident bytes of the list and its string payloads."""
        return (
            sys.getsizeof(self)
            + sys.getsizeof(self.values)
            + sum(sys.getsizeof(value) for value in self.values if value is not None)
        )


class _ListBuffer:
    """List column buffered as a child column plus cumulative int32 offsets."""

    def __init__(self, item: BufferFactory) -> None:
        """Create an empty child buffer and offset array.

        Args:
            item: Factory for the list's item buffer.
        """
        self.item: ColumnBuffer = item()
        """Buffer holding every element across all rows."""
        self.offsets: array[int] = array("i", [0])
        """Cumulative element count after each row; starts at zero."""
        self.valid: bytearray = bytearray()
        """One validity byte per row, ``1`` for valid."""
        self.nulls: int = 0
        """Number of null rows."""

    def append(self, value: object) -> None:
        """Append one row's list value or null.

        Args:
            value: Sequence of elements, or None.

        Raises:
            TypeError: If the value is neither a sequence nor None.
        """
        if value is None:
            self.valid.append(0)
            self.nulls += 1
            self.offsets.append(self.item.length())
            return
        if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
            raise TypeError(f"expected sequence, got {type(value)}")
        for element in value:
            self.item.append(element)
        self.valid.append(1)
        self.offsets.append(self.item.length())

    def length(self) -> int:
        """Return the number of buffered rows."""
        return len(self.offsets) - 1

    def arrow(self) -> pa.Array:
        """Assemble the buffered rows as a list array."""
        offsets = pa.array(self.offsets, type=pa.int32())
        return pa.ListArray.from_arrays(
            offsets,
            self.item.arrow(),
            mask=_null_mask(self.valid, self.nulls),
        )

    def nbytes(self) -> int:
        """Return the resident bytes of the child buffer and offsets."""
        return (
            sys.getsizeof(self)
            + sys.getsizeof(self.offsets)
            + sys.getsizeof(self.valid)
            + self.item.nbytes()
        )


class _StructBuffer:
    """Struct column buffered as one child column per field."""

    def __init__(self, fields: tuple[tuple[str, BufferFactory], ...]) -> None:
        """Create one child buffer per struct field.

        Args:
            fields: Field names paired with their buffer factories.
        """
        self.fields: tuple[tuple[str, ColumnBuffer], ...] = tuple(
            (name, factory()) for name, factory in fields
        )
        """Named child buffers in model field order."""
        self.valid: bytearray = bytearray()
        """One validity byte per row, ``1`` for valid."""
        self.nulls: int = 0
        """Number of null rows."""

    def append(self, value: object) -> None:
        """Append one struct value or null.

        Args:
            value: Struct instance, a positional tuple for the ``(bids, asks)``
                convention, or None.

        Raises:
            TypeError: If the value is neither a struct-like object nor None.
        """
        if value is None:
            self.valid.append(0)
            self.nulls += 1
            for _, child in self.fields:
                child.append(None)
            return
        if isinstance(value, tuple):
            for (_, child), element in zip(self.fields, value, strict=True):
                child.append(element)
        elif isinstance(value, msgspec.Struct):
            for name, child in self.fields:
                child.append(getattr(value, name))
        else:
            raise TypeError(f"expected struct or tuple, got {type(value)}")
        self.valid.append(1)

    def length(self) -> int:
        """Return the number of buffered rows."""
        return len(self.valid)

    def arrow(self) -> pa.Array:
        """Assemble the buffered rows as a struct array."""
        return pa.StructArray.from_arrays(
            [child.arrow() for _, child in self.fields],
            names=[name for name, _ in self.fields],
            mask=_null_mask(self.valid, self.nulls),
        )

    def nbytes(self) -> int:
        """Return the resident bytes of the child buffers and validity."""
        return (
            sys.getsizeof(self)
            + sys.getsizeof(self.fields)
            + sys.getsizeof(self.valid)
            + sum(child.nbytes() for _, child in self.fields)
        )


def _compile(info: ins.Type) -> BufferFactory:
    """Compile a msgspec inspect type into a column buffer factory.

    Args:
        info: Inspect type of one model field or nested element.

    Returns:
        Factory creating a fresh buffer for that type.

    Raises:
        NotImplementedError: For unsupported msgspec types or a tuple that is
            not the documented ``(bids, asks)`` pair.
    """
    if isinstance(info, ins.DecimalType):
        return _DecimalBuffer
    if isinstance(info, ins.IntType):
        return _IntBuffer
    if isinstance(info, ins.BoolType):
        return _BoolBuffer
    if isinstance(info, (ins.StrType, ins.LiteralType)):
        return _StrBuffer
    if isinstance(info, ins.ListType):
        item = _compile(info.item_type)
        return lambda: _ListBuffer(item)
    if isinstance(info, ins.StructType):
        fields = tuple((field.name, _compile(field.type)) for field in info.fields)
        return lambda: _StructBuffer(fields)
    if isinstance(info, ins.TupleType):
        if len(info.item_types) != 2:
            raise NotImplementedError(
                f"unsupported tuple shape; only (bids, asks) pairs are supported: {info.item_types}"
            )
        sides = tuple(
            (name, _compile(item))
            for name, item in zip(("bids", "asks"), info.item_types, strict=True)
        )
        return lambda: _StructBuffer(sides)
    if isinstance(info, ins.UnionType):
        non_null = [item for item in info.types if not isinstance(item, ins.NoneType)]
        if len(non_null) == 1:
            return _compile(non_null[0])
        raise NotImplementedError(f"unsupported union shape: {info.types}")
    raise NotImplementedError(f"unsupported msgspec type: {type(info)}")


class ColumnPlan(msgspec.Struct, frozen=True):
    """Compiled column plan for one msgspec event model.

    Holds the polars schema and one buffer factory per top-level field. A sink
    partition calls :meth:`new_buffer` to get fresh, independent buffers.
    """

    schema: dict[str, pl.DataType]
    """Polars schema the assembled frame must match, in model field order."""
    fields: tuple[tuple[str, BufferFactory], ...]
    """Top-level field names paired with their buffer factories."""

    def new_buffer(self) -> "RowBuffer":
        """Create a fresh row buffer for one partition.

        Returns:
            Empty row buffer matching this plan.
        """
        return RowBuffer(self)


class RowBuffer:
    """Mutable per-partition buffer holding one column buffer per model field."""

    def __init__(self, plan: ColumnPlan) -> None:
        """Create empty column buffers for every field in the plan.

        Args:
            plan: Compiled column plan for the model being buffered.
        """
        self._plan = plan
        self._columns: tuple[tuple[str, ColumnBuffer], ...] = tuple(
            (name, factory()) for name, factory in plan.fields
        )
        self.rows: int = 0
        """Number of rows appended so far."""

    def __len__(self) -> int:
        """Return the number of buffered rows."""
        return self.rows

    @property
    def schema(self) -> dict[str, pl.DataType]:
        """Return the polars schema the assembled frame will carry."""
        return self._plan.schema

    def append(self, event: msgspec.Struct) -> None:
        """Append one event, routing each field into its column buffer.

        Args:
            event: Event instance matching the plan's model.
        """
        for name, column in self._columns:
            column.append(getattr(event, name))
        self.rows += 1

    def table(self) -> pa.Table:
        """Assemble every column into an Arrow table in model field order.

        Returns:
            Table whose schema matches ``polars_schema`` for the model, with
            Decimal(18, 6) and List(Struct) columns preserved.
        """
        return pa.table({name: column.arrow() for name, column in self._columns})

    def frame(self) -> pl.DataFrame:
        """Assemble every column into Arrow arrays, then a polars frame.

        Returns:
            Frame whose schema and values match ``polars_schema`` for the model.
        """
        return cast("pl.DataFrame", pl.from_arrow(self.table()))

    def nbytes(self) -> int:
        """Return the resident bytes retained while this buffer is open.

        Returns:
            Sum over the column buffers, including referenced string payloads.
        """
        return sys.getsizeof(self) + sum(column.nbytes() for _, column in self._columns)


def compile_column_plan(model: type[msgspec.Struct]) -> ColumnPlan:
    """Compile a model's msgspec type into a column plan.

    Args:
        model: msgspec Struct event model to compile.

    Returns:
        Plan holding the model's polars schema and one buffer factory per field.

    Raises:
        TypeError: If the model is not a msgspec Struct.
    """
    info = ins.type_info(model)
    if not isinstance(info, ins.StructType):
        raise TypeError(f"event model must be a msgspec Struct: {model}")
    fields = tuple((field.name, _compile(field.type)) for field in info.fields)
    return ColumnPlan(schema=polars_schema(model), fields=fields)
