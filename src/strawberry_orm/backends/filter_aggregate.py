"""The ``aggregate`` arm of a relationship's filter: a total or an extreme.

``object: {orders: {aggregate: {where: ..., sum: {total: {lte: 500}}}}}`` is a
condition on the parent row, read in the same places as ``count``. ``sum`` over
no rows is 0. The others have no value over none, and a bound on no value is
not passed, nor is its negation: the database's own ``NOT`` decides.
"""

from __future__ import annotations

import dataclasses
import datetime
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import strawberry

from strawberry_orm.filters import TYPE_TO_LOOKUP, FloatComparisonLookup

#: The functions over numbers alone, whose result need not be a whole one.
NUMBER_AGGREGATES = ("sum", "avg", "median")
#: The functions over anything ordered, whose result is a value of the column.
EXTREME_AGGREGATES = ("min", "max")
FILTER_AGGREGATES = (*NUMBER_AGGREGATES, *EXTREME_AGGREGATES)

_NUMBERS = (int, float, Decimal)
_MOMENTS = (datetime.date, datetime.datetime, datetime.time)

AGGREGATE_MISPLACED = (
    "Filter aggregate is only valid directly under object.<relation>, where it "
    "reads the parent row's related rows. Put not, all or any around object."
)


def _bounds_type(name: str, lookups: dict[str, type]) -> type | None:
    if not lookups:
        return None
    namespace = {
        "__annotations__": {
            column: lookup | None for column, lookup in lookups.items()
        },
        **dict.fromkeys(lookups, strawberry.UNSET),
    }
    return strawberry.input(type(name, (), namespace))


def annotate_filter_aggregate(
    filter_cls: type, name: str, suffix: str, column_types: dict[str, Any], base: Any
) -> type | None:
    """Add ``aggregate`` to *filter_cls*, and return the input it takes.

    *base* is the model's filter whose columns *filter_cls* shares, if it
    shares one's: two inputs of one name cannot be in one schema. A
    ``@filter_field`` method named ``aggregate`` keeps the name, and a filter
    with no column to aggregate has no such arm.
    """
    if "aggregate" in filter_cls.__annotations__:
        return None
    base_type = getattr(base, "_aggregate_type", None)
    if base_type is not None:
        numbers, extremes = base_type._number_type, base_type._extreme_type
    else:
        numbers = _bounds_type(
            f"{name}NumberBounds{suffix}",
            {
                column: FloatComparisonLookup
                for column, type_ in column_types.items()
                if type_ in _NUMBERS
            },
        )
        extremes = _bounds_type(
            f"{name}ExtremeBounds{suffix}",
            {
                column: TYPE_TO_LOOKUP[type_]
                for column, type_ in column_types.items()
                if type_ in _NUMBERS or type_ in _MOMENTS
            },
        )
    if extremes is None:
        return None
    annotations: dict[str, Any] = {"where": filter_cls | None}
    if numbers is not None:
        annotations |= dict.fromkeys(NUMBER_AGGREGATES, numbers | None)
    annotations |= dict.fromkeys(EXTREME_AGGREGATES, extremes | None)
    aggregate_type = strawberry.input(
        type(
            f"{name}AggregateBounds{suffix}",
            (),
            {
                "__annotations__": annotations,
                **dict.fromkeys(annotations, strawberry.UNSET),
            },
        )
    )
    aggregate_type._number_type = numbers
    aggregate_type._extreme_type = extremes
    filter_cls.__annotations__["aggregate"] = aggregate_type | None
    filter_cls.aggregate = strawberry.UNSET  # type: ignore[attr-defined]
    return aggregate_type


def is_aggregate_arm(filter_input: Any, key: str) -> bool:
    """Whether *key* of *filter_input* is the ``aggregate`` arm, not a custom filter."""
    return key == "aggregate" and key not in getattr(
        type(filter_input), "_custom_filters", {}
    )


def relation_aggregate(filter_input: Any) -> Any | None:
    """The ``aggregate`` *filter_input*, a relationship's filter, sets, or ``None``."""
    aggregate = getattr(filter_input, "aggregate", None)
    if aggregate is strawberry.UNSET or not is_aggregate_arm(filter_input, "aggregate"):
        return None
    return aggregate


def _set_keys(value: Any) -> Iterator[tuple[str, Any]]:
    for key in type(value).__dataclass_fields__:
        held = getattr(value, key)
        if held is not None and held is not strawberry.UNSET:
            yield key, held


@dataclasses.dataclass(frozen=True)
class AggregateBound:
    """What *function* of *column* over the related rows has to pass."""

    function: str
    column: str
    lookup: Any

    @property
    def tests(self) -> list[tuple[str, Any]]:
        return list(_set_keys(self.lookup))


def set_bounds(aggregate: Any) -> list[AggregateBound]:
    """The bounds *aggregate* sets, those that test nothing included."""
    return [
        AggregateBound(function, column, lookup)
        for function, columns in _set_keys(aggregate)
        if function != "where"
        for column, lookup in _set_keys(columns)
    ]


def aggregate_bounds(aggregate: Any) -> list[AggregateBound]:
    """The bounds *aggregate* sets.

    One that tests nothing is refused, as is an aggregate that sets none: it
    would say nothing, and match every row.
    """
    bounds = set_bounds(aggregate)
    if not bounds or not all(bound.tests for bound in bounds):
        raise ValueError(
            f"Filter aggregate needs a bound on at least one of "
            f"{', '.join(FILTER_AGGREGATES)}, and a test in each it is given"
        )
    return bounds


def refuse_to_one_aggregate(relation: str) -> None:
    """Raise for an ``aggregate`` of *relation*, which a row has at most one of."""
    raise ValueError(
        f"Filter aggregate is only valid on a to-many relation, and {relation} "
        f"leads to at most one row. Filter on its column instead."
    )


def refuse_median(dialect: str) -> None:
    """Raise for a ``median`` on a database that has no way to work one out."""
    if not dialect.startswith("postgres"):
        raise ValueError(f"median is supported on PostgreSQL, not {dialect}.")
