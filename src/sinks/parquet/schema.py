"""Derivation of polars schemas from msgspec event models.

Given a msgspec Struct event model, derive the polars dtype of every field via
``msgspec.inspect``. Decimal values share the ``Decimal(18, 6)`` contract and
the repo's only tuple shape is the (bids, asks) pair — documented convention,
rendered as a Struct{bids, asks}.

``row_builder`` is retained as the dict representation the compact column
buffers replaced; ``script/prototypes/compact_book_buffer.py`` still uses it to
measure parity, but the sink no longer buffers rows.
"""

from collections.abc import Callable
from decimal import Decimal
from typing import cast

import msgspec
import msgspec.inspect as ins
import polars as pl

DECIMAL_DTYPE: pl.Decimal = pl.Decimal(18, 6)
"""Polars dtype for every msgspec Decimal field; sized for sizes, not just prices.

Precision 18 keeps the parquet backing an INT64 and allows up to
999,999,999,999.999999 — polymarket level sizes routinely exceed 10k, which
silently nulls out under precision 10 (max 9,999.999999).
"""

_QUANTUM: Decimal = Decimal("0.000001")
"""Quantum matching DECIMAL_DTYPE's scale of 6dp."""

type RowBuilder = Callable[[msgspec.Struct], dict[str, object]]
"""Compiled transformer turning an event instance into a column dict."""


def _identity(value: object) -> object:
    """Pass a value through unchanged.

    Args:
        value: Field value of a non-transforming type.

    Returns:
        The same value.
    """
    return value


def _quantize(value: object) -> object:
    """Quantize a Decimal value to the 6dp sink scale.

    Args:
        value: Field value of a msgspec Decimal field, expected to be a Decimal.

    Returns:
        The value quantized to 6dp.

    Raises:
        TypeError: If the value is not a Decimal.
    """
    if isinstance(value, Decimal):
        return value.quantize(_QUANTUM)
    raise TypeError(f"expected Decimal, got {type(value)}")


def _tuple_transform(info: ins.TupleType) -> Callable[[object], object]:
    """Compile a transformer for a two-element tuple of the (bids, asks) convention.

    Args:
        info: Inspect type of a tuple field.

    Returns:
        Transformer rendering the tuple as a Struct{bids, asks} dict.

    Raises:
        NotImplementedError: For tuples that are not (bids, asks) pairs.
    """
    if len(info.item_types) != 2:
        raise NotImplementedError(
            f"unsupported tuple shape; only (bids, asks) pairs are supported: {info.item_types}"
        )
    bids = _field_transform(info.item_types[0])
    asks = _field_transform(info.item_types[1])

    def transform(value: object) -> object:
        """Render a (bids, asks) tuple as a dict.

        Args:
            value: Two-element tuple field value.

        Returns:
            Dict with the tuple sides under bids/asks.
        """
        pair = cast("tuple[object, object]", value)
        return {"bids": bids(pair[0]), "asks": asks(pair[1])}

    return transform


def _list_transform(item: Callable[[object], object]) -> Callable[[object], object]:
    """Compile a transformer for a list field.

    Args:
        item: Transformer for the list's item type.

    Returns:
        Transformer walking each list element.
    """

    def transform(value: object) -> object:
        """Walk a list value element-wise.

        Args:
            value: List field value.

        Returns:
            List of transformed elements.
        """
        return [item(element) for element in cast("list[object]", value)]

    return transform


def _optional_transform(inner: Callable[[object], object]) -> Callable[[object], object]:
    """Compile a transformer for an optional field.

    Args:
        inner: Transformer for the non-null variant.

    Returns:
        Transformer passing None through and transforming otherwise.
    """

    def transform(value: object) -> object:
        """Pass None through, transform otherwise.

        Args:
            value: Optional field value.

        Returns:
            None or the transformed value.
        """
        return None if value is None else inner(value)

    return transform


def _struct_transform(info: ins.StructType) -> Callable[[object], object]:
    """Compile a recursive row transformer for a msgspec struct type.

    Args:
        info: Inspect struct type whose fields define the row dict.

    Returns:
        Transformer walking an instance to a column dict.
    """
    fields = [(f.name, _field_transform(f.type)) for f in info.fields]

    def transform(value: object) -> object:
        """Walk a struct instance to a column dict.

        Args:
            value: Struct instance matching the inspected type.

        Returns:
            Column dict with every field transformed.
        """
        struct = cast("msgspec.Struct", value)
        return {name: field(getattr(struct, name)) for name, field in fields}

    return transform


def _field_transform(info: ins.Type) -> Callable[[object], object]:
    """Compile a value transformer for one msgspec inspect type.

    Args:
        info: Inspect type of a field.

    Returns:
        Transformer walking the field value to its polars-compatible form.

    Raises:
        NotImplementedError: For unsupported msgspec types.
    """
    if isinstance(info, ins.DecimalType):
        return _quantize
    if isinstance(info, ins.StructType):
        return _struct_transform(info)
    if isinstance(info, ins.ListType):
        return _list_transform(_field_transform(info.item_type))
    if isinstance(info, ins.TupleType):
        return _tuple_transform(info)
    if isinstance(info, ins.UnionType):
        non_null = [t for t in info.types if not isinstance(t, ins.NoneType)]
        if len(non_null) == 1:
            return _optional_transform(_field_transform(non_null[0]))
        return _identity
    if isinstance(info, (ins.IntType, ins.StrType, ins.BoolType, ins.LiteralType)):
        return _identity
    raise NotImplementedError(f"unsupported msgspec type: {type(info)}")


def polars_dtype(info: ins.Type) -> pl.DataType:
    """Map a msgspec inspect type to its polars dtype.

    Args:
        info: Inspect type of one msgspec field.

    Returns:
        Polars dtype matching the inspect type.

    Raises:
        NotImplementedError: For unsupported msgspec types.
    """
    if isinstance(info, ins.StrType):
        return pl.String()
    if isinstance(info, ins.IntType):
        return pl.Int64()
    if isinstance(info, ins.BoolType):
        return pl.Boolean()
    if isinstance(info, ins.DecimalType):
        return DECIMAL_DTYPE
    if isinstance(info, ins.LiteralType):
        return pl.String()
    if isinstance(info, ins.ListType):
        return pl.List(polars_dtype(info.item_type))
    if isinstance(info, ins.StructType):
        return pl.Struct({f.name: polars_dtype(f.type) for f in info.fields})
    if isinstance(info, ins.TupleType):
        if len(info.item_types) != 2:
            raise NotImplementedError(
                f"unsupported tuple shape; only (bids, asks) pairs are supported: {info.item_types}"
            )
        return pl.Struct(
            {"bids": polars_dtype(info.item_types[0]), "asks": polars_dtype(info.item_types[1])}
        )
    if isinstance(info, ins.UnionType):
        non_null = [t for t in info.types if not isinstance(t, ins.NoneType)]
        if len(non_null) == 1:
            return polars_dtype(non_null[0])
        return pl.String()
    raise NotImplementedError(f"unsupported msgspec type: {type(info)}")


def polars_schema(model: type[msgspec.Struct]) -> dict[str, pl.DataType]:
    """Derive the polars schema for a msgspec event model.

    Args:
        model: msgspec Struct class to derive the schema for.

    Returns:
        Mapping of field name to polars dtype, in field order.

    Raises:
        TypeError: If the model is not a msgspec Struct.
    """
    info = ins.type_info(model)
    if not isinstance(info, ins.StructType):
        raise TypeError(f"event model must be a msgspec Struct: {model}")
    return {f.name: polars_dtype(f.type) for f in info.fields}


def row_builder(model: type[msgspec.Struct]) -> RowBuilder:
    """Derive the legacy recursive row builder for a msgspec event model.

    The sink no longer buffers rows; this builder is the dict reference the
    compact column buffers are measured against by
    ``script/prototypes/compact_book_buffer.py``.

    Args:
        model: msgspec Struct class to derive the builder for.

    Returns:
        Builder walking an instance to a column dict matching polars_schema,
        with Decimals quantized to 6dp and (bids, asks) tuples rendered as dicts.

    Raises:
        TypeError: If the model is not a msgspec Struct.
    """
    info = ins.type_info(model)
    if not isinstance(info, ins.StructType):
        raise TypeError(f"event model must be a msgspec Struct: {model}")
    transform = _struct_transform(info)
    return lambda event: cast("dict[str, object]", transform(event))
