"""The ``count`` arm of a relationship's filter: how many related rows match.

``object: {orders: {count: {where: ..., gte: 2}}}`` is a condition on the
parent row. Like ``isNull`` it says something about the hop, not about one
related row, so it means nothing at the top of a filter or across a relation
a row has at most one of, and is refused there.
"""

from __future__ import annotations

import operator
from collections.abc import Callable
from typing import Any

import strawberry

#: What each bound of a count compares it with.
COUNT_BOUNDS: dict[str, Callable[[Any, Any], Any]] = {
    "exact": operator.eq,
    "gte": operator.ge,
    "lte": operator.le,
    "gt": operator.gt,
    "lt": operator.lt,
}

COUNT_MISPLACED = (
    "Filter count is only valid directly under object.<relation>, where it "
    "counts the parent row's related rows. Put not, all or any around object."
)


def annotate_filter_count(filter_cls: type, type_name: str) -> type | None:
    """Add ``count`` to *filter_cls*, and return the input it takes.

    A ``@filter_field`` method named ``count`` keeps the name, and the filter
    has no such arm.
    """
    if "count" in filter_cls.__annotations__:
        return None
    annotations = {
        "where": filter_cls | None,
        **dict.fromkeys(COUNT_BOUNDS, int | None),
    }
    count_type = strawberry.input(
        type(
            type_name,
            (),
            {
                "__annotations__": annotations,
                **dict.fromkeys(annotations, strawberry.UNSET),
            },
        )
    )
    filter_cls.__annotations__["count"] = count_type | None
    filter_cls.count = strawberry.UNSET  # type: ignore[attr-defined]
    return count_type


def is_count_arm(filter_input: Any, key: str) -> bool:
    """Whether *key* of *filter_input* is the ``count`` arm, not a custom filter."""
    return key == "count" and key not in getattr(
        type(filter_input), "_custom_filters", {}
    )


def relation_count(filter_input: Any) -> Any | None:
    """The ``count`` *filter_input*, a relationship's filter, sets, or ``None``."""
    count = getattr(filter_input, "count", None)
    if count is strawberry.UNSET or not is_count_arm(filter_input, "count"):
        return None
    return count


def count_bounds(count: Any) -> dict[str, int]:
    """The bounds *count* sets, by name.

    One setting none is refused: it would say nothing, and match every row.
    """
    bounds = {
        name: value
        for name in COUNT_BOUNDS
        if (value := getattr(count, name)) is not None and value is not strawberry.UNSET
    }
    if not bounds:
        raise ValueError(
            f"Filter count needs at least one of {', '.join(COUNT_BOUNDS)}"
        )
    return bounds


def refuse_to_one_count(relation: str) -> None:
    """Raise for a ``count`` of *relation*, which a row has at most one of."""
    raise ValueError(
        f"Filter count is only valid on a to-many relation, and {relation} leads "
        f"to at most one row. Use isNull to ask whether there is one."
    )
