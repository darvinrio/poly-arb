"""Derivation of polars schemas from msgspec event models."""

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
    """Pass a value through unchanged."""
    return value


def _quantize(value: object) -> object:
    """Quantize a Decimal value to the 6dp sink scale."""
    if isinstance(value, Decimal):
        return value.quantize(_QUANTUM)
    raise TypeError(f"expected Decimal, got {type(value)}")


def _tuple_transform(info: ins.TupleType) -> Callable[[object], object]:
    """Compile a transformer for a two-element tuple of the (bids, asks) convention."""
    if len(info.item_types) != 2:
        raise NotImplementedError(
            f"unsupported tuple shape; only (bids, asks) pairs are supported: {info.item_types}"
        )
    bids = _field_transform(info.item_types[0])
    asks = _field_transform(info.item_types[1])

    def transform(value: object) -> object:
        """Render a (bids, asks) tuple as a dict."""
        pair = cast("tuple[object, object]", value)
        return {"bids": bids(pair[0]), "asks": asks(pair[1])}

    return transform


def _list_transform(item: Callable[[object], object]) -> Callable[[object], object]:
    """Compile a transformer for a list field."""

    def transform(value: object) -> object:
        """Walk a list value element-wise."""
        return [item(element) for element in cast("list[object]", value)]

    return transform


def _optional_transform(inner: Callable[[object], object]) -> Callable[[object], object]:
    """Compile a transformer for an optional field."""

    def transform(value: object) -> object:
        """Pass None through, transform otherwise."""
        return None if value is None else inner(value)

    return transform


def _struct_transform(info: ins.StructType) -> Callable[[object], object]:
    """Compile a recursive row transformer for a msgspec struct type."""
    fields = [(f.name, _field_transform(f.type)) for f in info.fields]

    def transform(value: object) -> object:
        """Walk a struct instance to a column dict."""
        struct = cast("msgspec.Struct", value)
        return {name: field(getattr(struct, name)) for name, field in fields}

    return transform


def _field_transform(info: ins.Type) -> Callable[[object], object]:
    """Compile a value transformer for one msgspec inspect type."""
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
    """Map a msgspec inspect type to its polars dtype."""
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
    """Derive the polars schema for a msgspec event model."""
    info = ins.type_info(model)
    if not isinstance(info, ins.StructType):
        raise TypeError(f"event model must be a msgspec Struct: {model}")
    return {f.name: polars_dtype(f.type) for f in info.fields}


def row_builder(model: type[msgspec.Struct]) -> RowBuilder:
    """Derive the legacy recursive row builder for a msgspec event model."""
    info = ins.type_info(model)
    if not isinstance(info, ins.StructType):
        raise TypeError(f"event model must be a msgspec Struct: {model}")
    transform = _struct_transform(info)
    return lambda event: cast("dict[str, object]", transform(event))
