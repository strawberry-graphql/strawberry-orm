"""The ``compare`` arm of a filter: a column tested against another column.

``compare: {field: "openedAt", lte: {field: "appliedAt", plus: "P30D"}}`` tests
two columns of one row. An operand given as ``outer`` reads the row a hop came
from instead: ``up: 1``, the default, is the row the nearest enclosing hop
started from.

Columns are named by checked strings rather than by an enum, as one type's
filter is used under every parent that reaches it, so what ``outer`` can name
is known only once the chain of hops is. A name is good for a column the row's
own filter offers in the schema that serves the request, so a comparison tells
nothing of a column the caller could not filter on.
"""

from __future__ import annotations

import dataclasses
import datetime
import math
import re
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import strawberry
from strawberry.types.scalar import ScalarWrapper

from strawberry_orm._quoting import quoted

NUMBER, DATE, DATETIME, TEXT = "number", "date", "datetime", "text"

_KINDS: dict[Any, str] = {
    int: NUMBER,
    float: NUMBER,
    Decimal: NUMBER,
    datetime.date: DATE,
    datetime.datetime: DATETIME,
    str: TEXT,
}
_MOMENTS = frozenset({DATE, DATETIME})

#: The tests of a comparison, by the name of the SQL operator each is.
COMPARE_TESTS = ("exact", "neq", "gt", "gte", "lt", "lte")

#: No two moments a database holds are further apart.
_LONGEST = datetime.timedelta(days=366 * 10_000)
_DURATION = re.compile(
    r"([+-]?)P(?=\d|T\d)(?:(\d{1,9})W)?(?:(\d{1,9})D)?"
    r"(?:T(?=\d)(?:(\d{1,9})H)?(?:(\d{1,9})M)?(?:(\d{1,9})S)?)?",
    re.ASCII,
)


def read_shift(value: Any) -> datetime.timedelta | int | float:
    """*value*, what ``plus`` takes: a number, or an ISO 8601 duration.

    Years and months are refused: they are no fixed length, and the databases
    do not agree on what a month after 31 January is.
    """
    if isinstance(value, datetime.timedelta):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if math.isfinite(value):
            return value
    elif isinstance(value, str) and (match := _DURATION.fullmatch(value)):
        sign, *parts = match.groups()
        weeks, days, hours, minutes, seconds = (int(part or 0) for part in parts)
        length = datetime.timedelta(
            weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds
        )
        if length <= _LONGEST:
            return -length if sign == "-" else length
    raise ValueError(
        f"{quoted(value)} is neither a number nor an ISO 8601 duration of weeks, "
        f"days, hours, minutes and whole seconds, such as P30D."
    )


class _Shift:
    """What ``plus`` holds, once read."""


ColumnShift = ScalarWrapper(_Shift)
ColumnShift._scalar_definition = dataclasses.replace(
    strawberry.scalar(
        name="ColumnShift",
        description=(
            "A number, or an ISO 8601 duration of weeks, days, hours, minutes and "
            "whole seconds, such as P30D or -PT12H."
        ),
        serialize=str,
        parse_value=read_shift,
    ),
    origin=_Shift,
)


@strawberry.input(description="A column of the row a hop came from.")
class OuterColumn:
    field: str
    up: int = strawberry.field(
        default=1,
        description="How many hops out the row is; 1 is where the nearest one started.",
    )


@strawberry.input(
    description=(
        "A column of the same row (field) or of a row further out (outer), "
        "multiplied by times and then moved by plus."
    )
)
class ColumnOperand:
    field: str | None = strawberry.UNSET
    outer: OuterColumn | None = strawberry.UNSET
    plus: ColumnShift | None = strawberry.UNSET  # type: ignore[valid-type]
    times: float | None = strawberry.UNSET


@strawberry.input(
    description="A column tested against others. Every test that is set must hold."
)
class ColumnComparison:
    field: str
    exact: ColumnOperand | None = strawberry.UNSET
    neq: ColumnOperand | None = strawberry.UNSET
    gt: ColumnOperand | None = strawberry.UNSET
    gte: ColumnOperand | None = strawberry.UNSET
    lt: ColumnOperand | None = strawberry.UNSET
    lte: ColumnOperand | None = strawberry.UNSET


def _given(value: Any) -> bool:
    return value is not None and value is not strawberry.UNSET


def comparable_columns(column_types: dict[str, Any]) -> set[str]:
    """The names among *column_types* of columns a comparison can read."""
    return {name for name, type_ in column_types.items() if type_ in _KINDS}


def annotate_filter_compare(filter_cls: type, column_types: dict[str, Any]) -> None:
    """Add ``compare`` to *filter_cls*, if it has a column to compare.

    A ``@filter_field`` method named ``compare`` keeps the name, and the
    filter has no such arm.
    """
    if "compare" not in filter_cls.__annotations__ and comparable_columns(column_types):
        filter_cls.__annotations__["compare"] = ColumnComparison | None
        filter_cls.compare = strawberry.UNSET  # type: ignore[attr-defined]


class FilterRow:
    """The row a part of a filter is about, and the one its hop started from."""

    def __init__(
        self, filter_type: type, model: Any, outer: FilterRow | None = None
    ) -> None:
        self.filter_type = filter_type
        self.model = model
        self.outer = outer
        self.depth: int = 0 if outer is None else outer.depth + 1
        #: How the backend reads this row from within a hop, where it needs more
        #: than the model to: set as it builds the hop that reaches the row.
        self.source: Any = None

    def hop(self, filter_type: type, model: Any) -> FilterRow:
        """The row a hop from this one reaches."""
        return FilterRow(filter_type, model, self)


@dataclasses.dataclass(frozen=True)
class Column:
    """A column of *row*, as the model names it."""

    row: FilterRow
    name: str
    python_type: Any

    @property
    def kind(self) -> str:
        return _KINDS[self.python_type]


@dataclasses.dataclass(frozen=True)
class Operand:
    """The right side of one test: a column, multiplied and then moved."""

    column: Column
    up: int
    times: float | Decimal | None
    plus: datetime.timedelta | int | float | Decimal | None

    @property
    def kind(self) -> str:
        """What the operand is once moved: a date moved by hours is a datetime."""
        if isinstance(self.plus, datetime.timedelta) and self.plus.seconds:
            return DATETIME
        return self.column.kind


@dataclasses.dataclass(frozen=True)
class Comparison:
    column: Column
    tests: tuple[tuple[str, Operand], ...]


def _column(row: FilterRow, name: str, info: Any) -> Column:
    """The column of *row* that *name*, as the schema spells it, names."""
    from strawberry.schema.name_converter import NameConverter

    schema = getattr(info, "schema", None)
    config = getattr(schema, "config", None)
    converter = getattr(config, "name_converter", None) or NameConverter()
    types = getattr(row.filter_type, "_column_types", {})
    columns = comparable_columns(types)
    field_type = getattr(row.filter_type, "_field_type", None)
    cut = getattr(schema, "_orm_cuts", {}).get(field_type)
    if cut is not None:
        columns &= cut.keep
    for python_name in columns:
        field = field_type.__strawberry_definition__.get_field(python_name)  # type: ignore[union-attr]
        if converter.from_field(field) == name:
            return Column(row, python_name, types[python_name])
    raise ValueError(
        f"{row.filter_type.__strawberry_definition__.name} has no column "  # type: ignore[attr-defined]
        f"{quoted(name)} to compare."
    )


def _outer_row(row: FilterRow, up: int) -> FilterRow:
    if up < 1:
        raise ValueError(f"Filter compare reads up {quoted(up)} rows; the least is 1.")
    found: FilterRow | None = row
    for _ in range(min(up, row.depth + 1)):
        found = found.outer  # type: ignore[union-attr]
    if found is None:
        raise ValueError(
            f"Filter compare reads a row {quoted(up)} up, and only {row.depth} "
            f"object hop(s) enclose it."
        )
    return found


def _moved_by(value: Any, column: Column) -> Any:
    """*value*, a number, in the type to work it into *column* with."""
    return Decimal(str(value)) if column.python_type is Decimal else value


def _operand(operand: Any, row: FilterRow, info: Any) -> Operand:
    if _given(operand.field) == _given(operand.outer):
        raise ValueError("Filter compare takes one of field and outer per operand.")
    up = 0
    name = operand.field
    if _given(operand.outer):
        up, name = operand.outer.up, operand.outer.field
        row = _outer_row(row, up)
    column = _column(row, name, info)
    times = plus = None
    if _given(operand.times):
        if column.kind != NUMBER or not math.isfinite(operand.times):
            raise ValueError("Filter compare multiplies a number, by a finite number.")
        times = _moved_by(operand.times, column)
    if _given(operand.plus):
        plus = read_shift(operand.plus)
        if isinstance(plus, datetime.timedelta) != (column.kind in _MOMENTS) or (
            column.kind == TEXT
        ):
            raise ValueError(
                "Filter compare adds a duration to a date or datetime, and a "
                "number to a number."
            )
        if column.kind == NUMBER:
            plus = _moved_by(plus, column)
    return Operand(column, up, times, plus)


def read_comparison(compare: Any, row: FilterRow, info: Any) -> Comparison:
    """*compare* on *row*, each name found and the kinds known to agree."""
    column = _column(row, compare.field, info)
    tests = []
    for test in COMPARE_TESTS:
        given = getattr(compare, test)
        if not _given(given):
            continue
        operand = _operand(given, row, info)
        if column.kind != operand.column.kind and not (
            {column.kind, operand.column.kind} <= _MOMENTS
        ):
            raise ValueError(
                f"Filter compare cannot test a {column.kind} against a "
                f"{operand.column.kind}."
            )
        if column.kind == TEXT and test not in ("exact", "neq"):
            raise ValueError("Filter compare tests text by exact and neq only.")
        tests.append((test, operand))
    if not tests:
        # It would say nothing, and match every row.
        raise ValueError(
            f"Filter compare needs at least one of {', '.join(COMPARE_TESTS)}"
        )
    return Comparison(column, tuple(tests))


def compare_tests(compare: Any) -> int:
    """How many tests *compare* sets."""
    return sum(_given(getattr(compare, test)) for test in COMPARE_TESTS)


def _parts(filter_input: Any) -> Iterator[tuple[Any, str, Any]]:
    """Every key set anywhere in *filter_input*, as ``(filter, key, value)``."""
    from strawberry_orm.backends.filter_aggregate import is_aggregate_arm
    from strawberry_orm.backends.filter_count import is_count_arm

    pending = [filter_input]
    while pending:
        node = pending.pop()
        if not _given(node):
            continue
        for key in type(node).__dataclass_fields__:
            value = getattr(node, key)
            if not _given(value):
                continue
            yield node, key, value
            if key in ("all", "any", "one_of"):
                pending.extend(value)
            elif key == "not_":
                pending.append(value)
            elif key == "object":
                pending.extend(
                    getattr(value, name) for name in type(value).__dataclass_fields__
                )
            elif is_count_arm(node, key) or is_aggregate_arm(node, key):
                pending.append(value.where)


def is_compare_arm(filter_input: Any, key: str) -> bool:
    """Whether *key* of *filter_input* is the ``compare`` arm, not a custom filter."""
    return key == "compare" and key not in getattr(
        type(filter_input), "_custom_filters", {}
    )


def reads_outer_rows(filter_input: Any) -> bool:
    """Whether a comparison anywhere in *filter_input* reads a row further out."""
    return any(
        is_compare_arm(node, key)
        and any(
            _given(operand := getattr(value, test)) and _given(operand.outer)
            for test in COMPARE_TESTS
        )
        for node, key, value in _parts(filter_input)
    )


def needs_row_of_its_own(filter_input: Any) -> bool:
    """Whether *filter_input* holds an arm that reads its row as a row.

    A ``compare`` or an ``aggregate`` can be neither true nor false. Tested in
    an ``EXISTS`` on the related row that is a miss, whatever is around the
    hop, where tested on a joined row it would leave the parent out of a
    negation as well.
    """
    from strawberry_orm.backends.filter_aggregate import is_aggregate_arm

    return any(
        is_compare_arm(node, key) or is_aggregate_arm(node, key)
        for node, key, _ in _parts(filter_input)
    )
