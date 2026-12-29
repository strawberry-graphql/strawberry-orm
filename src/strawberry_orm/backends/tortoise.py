"""Tortoise ORM backend -- built from scratch (no existing strawberry integration)."""

from __future__ import annotations

import datetime
import importlib
import inspect
import operator
import re
from collections import OrderedDict, defaultdict
from collections.abc import Callable, Iterable
from contextlib import asynccontextmanager, contextmanager
from decimal import Decimal
from functools import partial, wraps
from types import SimpleNamespace
from typing import Any

import strawberry
from pypika_tortoise import Table
from pypika_tortoise.terms import AggregateFunction, Criterion, Not, Term
from strawberry.extensions import SchemaExtension
from tortoise.expressions import Function as ExpressionFunction
from tortoise.expressions import Q
from tortoise.models import Model
from tortoise.queryset import QuerySet

from strawberry_orm._quoting import quoted
from strawberry_orm.backends.filter_aggregate import (
    AGGREGATE_MISPLACED,
    EXTREME_AGGREGATES,
    aggregate_bounds,
    is_aggregate_arm,
    refuse_median,
    refuse_to_one_aggregate,
    relation_aggregate,
)
from strawberry_orm.backends.filter_budget import check_filter_budget
from strawberry_orm.backends.filter_compare import (
    DATE,
    DATETIME,
    Comparison,
    FilterRow,
    is_compare_arm,
    needs_row_of_its_own,
    read_comparison,
)
from strawberry_orm.backends.filter_count import (
    COUNT_BOUNDS,
    COUNT_MISPLACED,
    count_bounds,
    is_count_arm,
    refuse_to_one_count,
    relation_count,
)
from strawberry_orm.backends.filter_pk_shortcut import (
    build_reference_object_filter_clause,
)
from strawberry_orm.filters import (
    is_fk_shortcut_lookup,
    is_reference_lookup,
)
from strawberry_orm.lazy_resolution import reads_relation
from strawberry_orm.optimizer import OptimizerExtension
from strawberry_orm.optimizer.planning import Planner, Relation, cast_type_name
from strawberry_orm.repo import _overrides
from strawberry_orm.upserts import _chunks, is_writing, writing

from ._base import (
    SCOPE_LIMIT_REFUSED,
    WRITE_REFUSED,
    AggregateMeta,
    BaseBackend,
    driver_errors,
    extract_element_type,
    inserts_only,
    invoke_custom_callback,
    key_in_range,
    model_is_type_of,
    past_a_hop,
    raised_by_orm,
    read_record,
    renew_record,
    requested_aggregates,
    unknown_filter_key,
    write_record,
)

#: Where the window puts each row's number within its group. Dropped again
#: before the row is turned back into a model, which knows no such column.
_ROW_NUMBER_ALIAS = "_orm_rn"
#: Columns PostgreSQL has no ``MIN`` or ``MAX`` of, even cast.
_UNRANKABLE_FIELDS = frozenset({"JSONField", "BinaryField", "TSVectorField"})

#: Where the grouped count puts each group's total.
_COUNT_ALIAS = "_orm_count"

#: What a client is told when a statement run by a read fails.
_READ_REFUSED = "Invalid filter expression"
#: Tortoise has no ``regex`` lookup, and its ``posix_regex`` cannot keep a
#: value longer than ``max_regex_text_length`` from the regex.
_NO_REGEX = (
    "Tortoise has no regex lookup this library can bound, so "
    "enable_regex_filters=True is not supported."
)

_TORTOISE_FIELD_MAP: dict[str, type] = {
    "IntField": int,
    "SmallIntField": int,
    "BigIntField": int,
    "FloatField": float,
    "DecimalField": Decimal,
    "CharField": str,
    "TextField": str,
    "BooleanField": bool,
    "DateField": datetime.date,
    "DatetimeField": datetime.datetime,
    "TimeField": datetime.time,
    "UUIDField": str,
    "JSONField": str,
}

_MANY_REL_TYPES = frozenset(
    {
        "BackwardFKRelation",
        "ManyToManyFieldInstance",
        "BackwardOneToOneRelation",
    }
)

_FORWARD_REL_TYPES = frozenset({"ForeignKeyFieldInstance", "OneToOneFieldInstance"})

_REL_FIELD_TYPES = _MANY_REL_TYPES | _FORWARD_REL_TYPES

#: Relations a row can have many of. A reverse one-to-one is in
#: ``_MANY_REL_TYPES`` for loading, but never repeats a row when joined.
_TO_MANY_REL_TYPES = frozenset({"BackwardFKRelation", "ManyToManyFieldInstance"})

#: How a to-many relation is annotated, the one sign of it before init.
_TO_MANY_ANNOTATIONS = ("ReverseRelation", "ManyToManyRelation")

_Ordering = tuple[str, bool, bool | None, bool | None]

# Tortoise querysets use ``__slots__`` without ``__weakref__``, so python-side
# orderings cannot be attached to the query or tracked with a WeakKeyDictionary.
# The entry therefore keeps the query alive (which pins its id) and is verified
# by identity on read: a recycled id must never inherit another query's order.
_QUERY_ORDERINGS: OrderedDict[int, tuple[Any, list[_Ordering]]] = OrderedDict()
_MAX_REMEMBERED_ORDERINGS = 1024


def _primary_key(value: Any) -> Any:
    return getattr(value, "id", getattr(value, "pk", None))


def _relation_kind(field: Any) -> str | None:
    """Which of Tortoise's relation fields *field* is, or ``None`` for a column.

    Read off the class's bases: ``OneToOneFieldInstance`` is itself a
    ``ForeignKeyFieldInstance``, and a field class of an app's own derives
    from one of these.
    """
    for cls in type(field).__mro__:
        if cls.__name__ in _REL_FIELD_TYPES:
            return cls.__name__
    return None


def _resolve_related_model(
    model: type, field: Any, annotation: str | None = None
) -> type | None:
    """The model *field* of *model* points at, before ``Tortoise.init`` too.

    Until init a relation only names its model, as ``"app.Model"`` or in an
    annotation, so the name is looked up in *model*'s own module.
    """
    related_model = getattr(field, "related_model", None)
    if related_model is not None:
        return related_model
    model_name = getattr(field, "model_name", None)
    if isinstance(model_name, type):
        return model_name
    if isinstance(model_name, str):
        target_name = model_name.split(".")[-1]
    elif annotation and (
        match := re.search(r"\[\s*[\"']?([A-Za-z_][A-Za-z0-9_]*)", annotation)
    ):
        target_name = match.group(1)
    else:
        return None
    found = getattr(importlib.import_module(model.__module__), target_name, None)
    return found if isinstance(found, type) and issubclass(found, Model) else None


def _foreign_key_type(field: Any, related_model: type | None) -> type:
    """The Python type of the key a forward relation stores, as its column reads."""
    target = getattr(field, "to_field_instance", None)
    if target is None and related_model is not None:
        meta = related_model._meta  # type: ignore[attr-defined]
        target = meta.fields_map.get(field.to_field or meta.pk_attr)
    fk_type = (
        int if target is None else _TORTOISE_FIELD_MAP.get(type(target).__name__, str)
    )
    if getattr(field, "null", False):
        return fk_type | None  # type: ignore[return-value]
    return fk_type


def _remember_query_ordering(
    query: Any,
    orderings: list[_Ordering],
) -> None:
    _QUERY_ORDERINGS[id(query)] = (query, orderings)
    _QUERY_ORDERINGS.move_to_end(id(query))
    while len(_QUERY_ORDERINGS) > _MAX_REMEMBERED_ORDERINGS:
        _QUERY_ORDERINGS.popitem(last=False)


def _query_orderings(
    query: Any,
) -> list[_Ordering] | None:
    entry = _QUERY_ORDERINGS.get(id(query))
    if entry is None or entry[0] is not query:
        return None
    return entry[1]


class _PlannedPrefetch:
    """One relation in a query's load plan, with the relations under it.

    ``token`` is the edge's own ``scope=``, which the cache it fills is marked
    with. ``tag`` is left on every row its scoped queryset reads.
    """

    __slots__ = (
        "related_model",
        "forward",
        "many_to_many",
        "scope",
        "token",
        "tag",
        "children",
    )

    def __init__(
        self, related_model: type, field_cls: str, scope: Any, token: Any = None
    ) -> None:
        self.related_model = related_model
        self.forward = field_cls in _FORWARD_REL_TYPES
        self.many_to_many = field_cls == "ManyToManyFieldInstance"
        self.scope = scope
        self.token = token
        self.tag = object()
        self.children: dict[str, _PlannedPrefetch] = {}


#: On a row a scoped prefetch read: that prefetch's tag.
_LOADED_BY = "_strawberry_orm_loaded_by"


def _tagging(queryset: Any, tag: object) -> Any:
    """*queryset*, and every one cloned from it, leaving *tag* on each row it reads."""

    class Tagging(type(queryset)):  # type: ignore[misc]
        __slots__ = ()

        async def _execute(self) -> Any:
            rows = await super()._execute()
            for row in rows if isinstance(rows, list) else [rows]:
                if isinstance(row, Model):
                    row.__dict__[_LOADED_BY] = tag
            return rows

    tagged = queryset._clone()
    tagged.__class__ = Tagging
    return tagged


def _read_by(row: Any, name: str, tag: object) -> bool:
    """Whether every row *name* holds on *row* was read by the load *tag* names."""
    held = _held(row, name)
    rows = held if isinstance(held, list) else [] if held is None else [held]
    return all(item.__dict__.get(_LOADED_BY) is tag for item in rows)


class _PrefetchPlanner(Planner):
    """Plans ``prefetch_related`` lookups, each scope a callable on its queryset."""

    def relation(self, model: type, name: str) -> Relation | None:
        field_obj = model._meta.fields_map.get(name)  # type: ignore[attr-defined]
        field_cls = _relation_kind(field_obj)
        if field_cls is None:
            return None
        return Relation(name, field_obj.related_model, field_cls)

    def build(
        self, model: type, key: str, load: Any, scope: Any, owner: str
    ) -> _PlannedPrefetch:
        related = load.relation.related
        return _PlannedPrefetch(
            related_model=related,
            field_cls=load.relation.detail,
            scope=self._scope(related, scope),
            token=scope,
        )

    def _scope(self, related: type, load_fn: Any) -> Any:
        """The related type's ``scope_rows``, then *load_fn*, or ``None`` for neither."""
        nested_get_qs = self.backend._type_querysets.get(related)
        if nested_get_qs is None and load_fn is None:
            return None
        info = self.info
        call_row_scope = self.backend.call_row_scope

        def combined(qs: Any) -> Any:
            if nested_get_qs is not None:
                qs = call_row_scope(nested_get_qs, qs, info)
            if load_fn is not None:
                qs = call_row_scope(load_fn, qs, info)
            return qs

        return combined


def _prefetch_lookups(plan: dict[str, _PlannedPrefetch]) -> list[Any]:
    """Tortoise lookups for *plan*, nesting each level inside its parent's queryset.

    Nested paths such as ``posts__tags`` are spelled as ``Prefetch`` objects:
    Tortoise does not always apply the string form on reverse relations.
    Forward relations stay unscoped here, and a many-to-many relation's
    children are loaded afterwards, because Tortoise drops ``Prefetch``
    objects nested under one; see ``_finish_prefetches``.
    """
    from tortoise.query_utils import Prefetch

    lookups: list[Any] = []
    for name, load in plan.items():
        children = [] if load.many_to_many else _prefetch_lookups(load.children)
        scoped = load.scope is not None and not load.forward
        if not scoped and not children:
            lookups.append(name)
            continue
        queryset = load.related_model.all()
        if scoped:
            queryset = load.scope(queryset)
        if children:
            queryset = queryset.prefetch_related(*children)
        lookups.append(
            Prefetch(name, _tagging(queryset, load.tag) if scoped else queryset)
        )
    return lookups


async def _prefetch_onto(
    model: type, rows: list[Any], lookups: list[Any], db: Any = None
) -> None:
    """Prefetch *lookups* onto rows already in memory.

    ``fetch_for_list`` only takes strings, so this runs the queryset's own
    prefetch step, which takes ``Prefetch`` objects too.
    """
    queryset = model.all().prefetch_related(*lookups)  # type: ignore[attr-defined]
    db = db or model._choose_db()  # type: ignore[attr-defined]
    executor = db.executor_class(
        model=model,
        db=db,
        prefetch_map=queryset._prefetch_map,
        prefetch_queries=queryset._prefetch_queries,
    )
    await executor._execute_prefetch_queries(rows)


def _cached_related(rows: list[Any], name: str) -> list[Any]:
    """The rows cached under relation *name* on *rows*, each once."""
    related: dict[int, Any] = {}
    for row in rows:
        value = row.__dict__.get(f"_{name}")
        if value is None:
            continue
        if isinstance(value, Model):
            related.setdefault(id(value), value)
        elif getattr(value, "_fetched", False):
            for item in value.related_objects:
                related.setdefault(id(item), item)
    return list(related.values())


def _held(row: Any, name: str) -> Any:
    """What relation *name* holds on *row*: its loaded list, the related row or ``None``.

    Each prefetch gives a relation a new list, so a mark made with this stops
    holding once another load replaces what it vouched for.
    """
    value = row.__dict__.get(f"_{name}")
    return (
        value if isinstance(value, Model) else getattr(value, "related_objects", None)
    )


def _keyed_rows(query: Any) -> Any:
    """*query*, to be read for the keys of its rows, still allowing just those.

    Tortoise leaves a limit of none out of a ``values()`` query, which would
    then allow every row (and keeps an offset, which SQLite refuses without a
    limit), and ``first()`` replaces it, so a query allowing no rows says so
    with a condition instead. Ordering means nothing to a set of keys, unless
    it picks the rows a limit keeps.
    """
    if query._limit == 0:
        return query.filter(pk__in=[]).offset(0)
    if query._limit is None and not query._offset:
        return query.order_by()
    return query


def _query_bounds(query: Any) -> tuple[Any, Any]:
    return getattr(query, "_limit", None), getattr(query, "_offset", None) or None


async def _hide_scoped_out(
    rows: list[Any], name: str, load: _PlannedPrefetch
) -> list[Any]:
    """Drop cached forward rows *load*'s scope rejects, leaving the FK alone.

    Returns the rows whose cache now holds only what the scope allows: not one
    whose cache something replaced while the scope was being checked.
    """
    cache_attr = f"_{name}"
    pk_attr = load.related_model._meta.pk_attr  # type: ignore[attr-defined]
    cached = [row.__dict__.get(cache_attr) for row in rows]
    pks = {getattr(obj, pk_attr) for obj in cached if obj is not None}
    visible: set[Any] = set()
    if pks:
        scoped = load.scope(
            load.related_model.filter(**{f"{pk_attr}__in": list(pks)})  # type: ignore[attr-defined]
        )
        visible = set(await _keyed_rows(scoped).values_list(pk_attr, flat=True))
    vouched: list[Any] = []
    for row, obj in zip(rows, cached, strict=True):
        if cache_attr not in row.__dict__ or row.__dict__[cache_attr] is not obj:
            continue
        if obj is not None and getattr(obj, pk_attr) not in visible:
            row.__dict__[cache_attr] = None
        vouched.append(row)
    return vouched


def _counting_call(original: Any, counter: list[int]) -> Any:
    """Wrap an async client method so each call bumps *counter*."""

    async def _counted(*args: Any, **kwargs: Any) -> Any:
        counter[0] += 1
        return await original(*args, **kwargs)

    return _counted


def _statement_counter(client: Any) -> list[int]:
    """How many statements *client* has run, counted from the first call.

    The client is shared by every request, and probes overlap, so the hook is
    put on once and never taken off: a probe that swapped the client's methods
    in and out put back whatever it had found, another probe's included.
    """
    counter = getattr(client, "_strawberry_orm_statements", None)
    if counter is None:
        counter = [0]
        for name in ("execute_query", "execute_query_dict"):
            setattr(client, name, _counting_call(getattr(client, name), counter))
        client._strawberry_orm_statements = counter
    return counter


def _reading(method: Any) -> Any:
    """*method*, a read, raising only what :func:`_read_errors` lets a client see."""

    @wraps(method)
    async def _read(*args: Any, **kwargs: Any) -> Any:
        with _read_errors():
            return await method(*args, **kwargs)

    return _read


class TortoiseBackend(BaseBackend):
    """Backend adapter for Tortoise ORM (async)."""

    def __init__(
        self,
        *,
        max_filter_depth: int = 10,
        max_filter_branches: int = 50,
        enable_regex_filters: bool = False,
        max_in_list_size: int = 500,
        **kwargs: Any,
    ) -> None:
        if enable_regex_filters:
            raise ValueError(_NO_REGEX)
        super().__init__(**kwargs)
        self._type_cache: dict[tuple[int, str], type] = {}
        self._max_filter_depth = max_filter_depth
        self._max_filter_branches = max_filter_branches
        self._enable_regex_filters = False
        self._max_in_list_size = max_in_list_size

    def _introspect_model(
        self, model: type
    ) -> list[tuple[str, type, bool, type | None]]:
        """Return (field_name, python_type, is_relation, related_model) for each
        field on a Tortoise model."""
        meta = model._meta  # type: ignore[attr-defined]
        result: list[tuple[str, type, bool, type | None]] = []
        seen: set[str] = set()

        for name, field_obj in meta.fields_map.items():
            if name in seen:
                # The ``<name>_id`` column init adds, listed with its relation.
                continue
            kind = _relation_kind(field_obj)

            if kind in _MANY_REL_TYPES:
                related_model = _resolve_related_model(model, field_obj)
                result.append((name, Any, True, related_model))
                seen.add(name)
                continue

            if kind in _FORWARD_REL_TYPES:
                related_model = _resolve_related_model(model, field_obj)
                result.append((name, Any, True, related_model))
                fk_type = _foreign_key_type(field_obj, related_model)
                result.append((f"{name}_id", fk_type, False, related_model))
                seen.update((name, f"{name}_id"))
                continue

            py_type = _TORTOISE_FIELD_MAP.get(type(field_obj).__name__, str)
            result.append((name, py_type, False, None))
            seen.add(name)

        # Reverse relations are often only visible through type annotations
        # before Tortoise has fully initialized model metadata.
        for name, annotation in getattr(model, "__annotations__", {}).items():
            if name in seen or not isinstance(annotation, str):
                continue
            if "Relation[" not in annotation:
                continue  # pragma: no cover
            related_model = _resolve_related_model(model, None, annotation)
            result.append((name, Any, True, related_model))  # pragma: no cover
            seen.add(name)

        return result

    def _required_columns(self, model: type) -> set[str]:
        return {
            f"{name}_id" if _relation_kind(field) in _FORWARD_REL_TYPES else name
            for name, field in model._meta.fields_map.items()  # type: ignore[attr-defined]
            # ``required`` overlooks the time Tortoise stamps on a save.
            if field.required
            and not getattr(field, "auto_now", False)
            and not getattr(field, "auto_now_add", False)
        }

    def _get_pk_names(self, model: type) -> set[str]:
        meta = model._meta  # type: ignore[attr-defined]
        return {meta.pk_attr}

    def _row_keys(self, model: type) -> set[str]:
        meta = model._meta  # type: ignore[attr-defined]
        names = set()
        for name, field in meta.fields_map.items():
            if field.pk:
                names.add(name)
                # A relation's column is marked as the key for a one-to-one
                # field only, not for a foreign key.
                if hasattr(field, "related_model"):
                    names.add(field.source_field)
        return names

    # -- Type generation -----------------------------------------------------

    def type(self, model: type, **kwargs: Any) -> Any:
        include = kwargs.get("include")
        exclude = kwargs.get("exclude")
        name = kwargs.get("name")
        filters = kwargs.get("filters")
        order = kwargs.get("order")
        group = kwargs.get("group")
        aggregate = kwargs.get("aggregate")

        def decorator(cls: type) -> Any:
            cls.is_type_of = model_is_type_of(model, cls.__dict__.get("is_type_of"))  # type: ignore[method-assign]

            fields_meta = self._introspect_model(model)
            col_types: dict[str, type] = {}
            rel_fields: dict[str, dict[str, Any]] = {}

            for fname, ftype, is_relation, rel_model in fields_meta:
                if is_relation:
                    rel_fields[fname] = {"model": rel_model}
                else:
                    column = model._meta.fields_map.get(fname)  # type: ignore[attr-defined]
                    if getattr(column, "null", False):
                        ftype = ftype | None  # type: ignore[assignment]
                    col_types[fname] = ftype

            type_name = self._process_type_annotations(
                cls,
                model,
                col_types,
                include=include,
                exclude=exclude,
                name=name,
                filters=filters,
                order=order,
                group=group,
                aggregate=aggregate,
            )

            annotations = getattr(cls, "__annotations__", {})
            for field_name in list(annotations):
                if field_name not in rel_fields:
                    continue
                if field_name in vars(cls):
                    continue  # pragma: no cover
                ann = annotations[field_name]
                rel_model = rel_fields[field_name]["model"]
                el_type = extract_element_type(ann)
                if el_type is None:
                    # A to-one relation. No arguments to generate, but it
                    # still needs a resolver so the scope is applied when the
                    # parent arrives already materialized.
                    setattr(
                        cls,
                        field_name,
                        _make_tortoise_to_one_resolver(
                            self, field_name, rel_model, ann
                        ),
                    )
                    continue

                f_type, o_type = self._relation_inputs(cls, field_name, el_type)

                if f_type or o_type:
                    setattr(
                        cls,
                        field_name,
                        _make_tortoise_rel_resolver(
                            self,
                            field_name,
                            rel_model,
                            f_type,
                            o_type,
                        ),
                    )
                else:

                    def _make_resolver(
                        fname: str,
                        related_model: type,
                        return_ann: Any,
                        backend: Any,
                    ) -> Any:
                        async def resolver(self: Any, info: Any) -> Any:
                            from strawberry_orm.lazy_resolution import (
                                _tortoise_relation_prefetched,
                                relation_cache_is_scoped,
                            )

                            rel_value = getattr(self, fname)
                            restrict = backend.relation_scope(type(self), fname, info)
                            # A cache is returned only when this library filled
                            # it after applying scope_rows. A prefetch in the
                            # resolver is re-queried.
                            if _tortoise_relation_prefetched(self, fname) and (
                                restrict is None
                                or relation_cache_is_scoped(
                                    self,
                                    fname,
                                    scope=backend._field_scope(type(self), fname, info),
                                    held=_held,
                                )
                            ):
                                return list(rel_value)
                            qs = (
                                rel_value.all()
                                if hasattr(rel_value, "all")
                                else related_model.filter(
                                    pk__in=[item.id for item in list(rel_value)]
                                )
                            )
                            qs = backend._apply_nested_queryset(
                                qs,
                                type(self),
                                fname,
                                related_model,
                                info,
                            )
                            with _read_errors():
                                rows = list(await qs)
                            return _apply_python_ordering(rows, _query_orderings(qs))

                        resolver.__name__ = fname
                        resolver.__annotations__ = {
                            "info": strawberry.types.Info,
                            "return": return_ann,
                        }
                        return strawberry.field(
                            resolver=reads_relation(resolver, fname)
                        )

                    setattr(
                        cls,
                        field_name,
                        _make_resolver(field_name, rel_model, ann, self),
                    )

            self._check_lazy_relation_fields(cls, model, annotations)
            return self._finalize_type(cls, model, type_name, name)

        return decorator

    # -- Query application ----------------------------------------------------

    def apply_filters(
        self, query: Any, filter_input: Any, model: type, info: Any = None
    ) -> Any:
        check_filter_budget(
            filter_input,
            max_depth=self._max_filter_depth,
            max_branches=self._max_filter_branches,
            max_values=self._max_in_list_size,
            max_regex_filters=self._max_regex_filters,
            max_text_length=self._max_filter_text_length,
            max_value_length=self._max_filter_value_length,
            info=info,
        )
        with self.filtering(model, info):
            q_obj, query = _build_tortoise_filter(
                filter_input,
                query=query,
                model=model,
                info=info,
                backend=self,
                max_depth=self._max_filter_depth,
                max_branches=self._max_filter_branches,
                enable_regex=self._enable_regex_filters,
                max_in_list_size=self._max_in_list_size,
            )
        if q_obj is not None:
            _tortoise_checked_q(model, q_obj)
            if self.filter_crosses_to_many(filter_input, model):
                # Matched in a subquery, so the outer query keeps each row once.
                from tortoise.expressions import Q, Subquery

                pk = model._meta.pk_attr  # type: ignore[attr-defined]
                matching = model.filter(q_obj).values_list(pk, flat=True)  # type: ignore[attr-defined]
                q_obj = Q(**{f"{pk}__in": Subquery(matching)})
            query = query.filter(q_obj)
        return query

    def apply_ordering(
        self, query: Any, order_input: Any, model: type, info: Any = None
    ) -> Any:
        from strawberry_orm.grouping import SetOrder, order_terms

        clauses: list[str] = []
        python_orderings: list[tuple[str, bool, bool | None, bool | None]] = []
        for term in order_terms(self, model, order_input):
            if isinstance(term, SetOrder):
                # Annotated, so the rows carry it for an order kept in Python.
                name = f"_orm{term.path.alias}"
                query._choose_db_if_not_chosen()
                base = model._meta.basetable  # type: ignore[attr-defined]
                together = _together(self, query._db, base, term.path, info)
                query = query.annotate(**{name: together})
                python_orderings.append((name, term.descending, None, None))
                clauses.append(f"-{name}" if term.descending else name)
                continue
            entry_orderings, query = _build_tortoise_ordering(
                term, query=query, model=model, info=info, backend=self
            )
            for (
                col_name,
                descending,
                nulls_first,
                nulls_last,
            ) in entry_orderings:
                python_orderings.append((col_name, descending, nulls_first, nulls_last))
                if nulls_first or nulls_last:
                    # Ordered in the database too: a page is cut there.
                    rank = f"_orm_nulls{len(clauses)}"
                    nulls = "first" if nulls_first else "last"
                    query = query.annotate(**{rank: _NullsRank(col_name, nulls)})
                    clauses.append(rank)
                clauses.append(f"-{col_name}" if descending else col_name)
        if clauses:
            query = query.order_by(*clauses)
        if python_orderings:
            _remember_query_ordering(query, python_orderings)
        return query

    # -- Related list refs ---------------------------------------------------

    async def apply_ref_list(
        self,
        instance: Any,
        field: str,
        refs: list[Any],
        info: Any,
        *,
        authorize: Any | None = None,
    ) -> None:
        from tortoise.transactions import in_transaction

        from strawberry_orm.upserts import run_async

        writer = self._ref_list_writer(instance, field, refs, info, authorize)
        spec = self._upsert_relation_spec(type(instance), field)
        with _reads_where_writes_go(), _write_errors():
            async with (
                in_transaction(_write_connection(type(instance))) as client,
                writer._ops.deferring(client),
            ):
                await run_async(writer.apply_refs(instance, spec, refs))

    # -- Upserts -------------------------------------------------------------

    async def apply_upsert(
        self, payload: Any, info: Any, *, authorize: Any | None = None
    ) -> Any:
        from tortoise.transactions import in_transaction

        from strawberry_orm.upserts import run_async

        writer = self._upsert_writer(info, authorize)
        writer.validate_root(payload)
        model = type(payload).__orm_model__
        with _reads_where_writes_go(), _write_errors():
            async with (
                in_transaction(_write_connection(model)) as client,
                writer._ops.deferring(client),
            ):
                return await run_async(writer.apply_root(payload))

    def _upsert_ops(self, info: Any) -> Any:
        return _TortoiseUpsertOps(info, defer=self._batch_writes)

    def _upsert_relation_spec(self, model: type, field: str) -> Any:
        from strawberry_orm.mutations import _tortoise_relation_specs

        return _tortoise_relation_specs(model, self._row_keys)[field]

    def _find_for_upsert(
        self, repo: Any, model: type, query: dict[str, Any], info: Any
    ) -> Any:
        return self._find_for_upsert_async(repo, model, query, info)

    async def _find_for_upsert_async(
        self, repo: Any, model: type, query: dict[str, Any], info: Any
    ) -> Any:
        rows = self.call_repo_scope(repo, model.all(), info).filter(
            **self._upsert_lookup_kwargs(query)
        )
        return self._single_upsert_match(model, list(await rows.limit(2)))

    def _write_rows(self, model: type) -> Any:
        return model.all()

    def _find_many_for_upsert(
        self, repo: Any, model: type, lookups: list[dict[str, Any]], info: Any
    ) -> Any:
        return self._find_many_for_upsert_async(repo, model, lookups, info)

    async def _find_many_for_upsert_async(
        self, repo: Any, model: type, lookups: list[dict[str, Any]], info: Any
    ) -> Any:
        from tortoise.expressions import Q

        from strawberry_orm.upserts import match_lookups

        names = list(lookups[0])
        rows = self.call_repo_scope(repo, model.all(), info)
        if len(names) == 1:
            (name,) = self._upsert_lookup_kwargs({names[0]: None})
            rows = rows.filter(
                **{f"{name}__in": [lookup[names[0]] for lookup in lookups]}
            )
        else:
            rows = rows.filter(
                Q(
                    *(Q(**self._upsert_lookup_kwargs(lookup)) for lookup in lookups),
                    join_type="OR",
                )
            )
        limit = self._batch_limit(lookups)
        return match_lookups(
            lookups,
            list(await rows.limit(limit)),
            lambda row, name: row.pk if name == "id" else getattr(row, name),
            limit=limit,
        )

    def _get_many(self, repo: Any, model: type, pks: list[Any], info: Any) -> Any:
        raise TypeError(
            "Tortoise backend is async-only; override _get_many_async instead"
        )

    async def _get_many_async(
        self, repo: Any, model: type, pks: list[Any], info: Any
    ) -> Any:
        rows = self.call_repo_scope(repo, model.all(), info).filter(pk__in=pks)
        found, unknown = self._rows_by_key(
            repo,
            model,
            pks,
            list(await rows.limit(self._batch_limit(pks))),
            lambda row: row.pk,
        )
        for index in unknown:
            found[index] = await repo._get_async(model, pks[index], info)
        return found

    # -- Grouping / aggregation -----------------------------------------------

    @_reading
    async def apply_aggregation(
        self, query: Any, info: Any, aggregate_meta: AggregateMeta
    ) -> Any:
        requested = requested_aggregates(info, "aggregates", aggregate_meta) or {}
        if not requested:
            return aggregate_meta.aggregates_type(count=0)

        rows = _GroupedRows(self, query, aggregate_meta.model, [], info)
        aggregates = rows.aggregates(requested)
        if not aggregates:
            return aggregate_meta.build_aggregates(None, requested)
        stmt = rows.stmt.select(
            *(term.as_(name) for name, (term, _) in aggregates.items())
        )
        (found,) = await rows.execute(stmt)
        values = {name: read(found[name]) for name, (_, read) in aggregates.items()}
        return aggregate_meta.build_aggregates(SimpleNamespace(**values), requested)

    def relation_hop(self, model: type, relation: str) -> Any:
        from strawberry_orm.grouping import GroupHop

        field = model._meta.fields_map.get(relation)  # type: ignore[attr-defined]
        if field is None:
            # Before Tortoise.init, a reverse relation is only its annotation.
            annotation = str(model.__annotations__.get(relation, ""))
            target = next(
                (
                    rel
                    for name, _, _, rel in self._introspect_model(model)
                    if name == relation
                ),
                None,
            )
            return GroupHop(
                relation=relation,
                model=model,
                target=target,
                many=any(f"{kind}[" in annotation for kind in _TO_MANY_ANNOTATIONS),
            )
        return GroupHop(
            relation=relation,
            model=model,
            target=field.related_model,
            many=_relation_kind(field) in _TO_MANY_REL_TYPES,
        )

    def together_reader(self, model: type, column: str, interval: Any) -> Any:
        # Read as a grouped column is: through the field, which puts a
        # datetime in the configured time zone, unless cut to a period, which
        # is read as the driver hands it over, in UTC on PostgreSQL.
        read = super().together_reader(model, column, interval)
        if interval is not None:
            return lambda value: _in_utc(read(value))
        field = model._meta.fields_map[column]  # type: ignore[attr-defined]
        return lambda value: field.to_python_value(read(value))

    @_reading
    async def apply_grouping(
        self,
        query: Any,
        paths: list[Any],
        info: Any,
        aggregate_meta: AggregateMeta,
        *,
        order_input: Any | None = None,
    ) -> list[Any]:
        from pypika_tortoise import functions
        from pypika_tortoise.terms import Field

        from strawberry_orm.grouping import build_group, within_max_groups

        model = aggregate_meta.model
        requested = (
            requested_aggregates(info, "groups.aggregates", aggregate_meta) or {}
        )
        rows = _GroupedRows(self, query, model, paths, info)
        aggregates = rows.aggregates(requested)
        ordering = rows.ordering(query, order_input)
        # Grouped and sorted by alias: PostgreSQL does not see an expression
        # written out again, with its bound values bound again, as the same one.
        aliases = [Field(alias) for alias in rows.values]
        stmt = rows.stmt.select(
            *rows.selected(),
            *(term.as_(name) for name, (term, _) in aggregates.items()),
        ).groupby(*aliases)
        # Read in the connection's order, a group starts at its least value of
        # each clause, or its greatest for a descending one.
        for term, field, descending, nulls in ordering:
            ranked = rows.rankable(term, field)
            if ranked is None:
                continue
            first = (functions.Max if descending else functions.Min)(ranked)
            stmt = _order_by(stmt, first, descending, nulls)
        for alias in aliases:
            stmt = stmt.orderby(alias)
        stmt = stmt.limit(self._max_groups + 1)

        groups = []
        for found in within_max_groups(
            list(await rows.execute(stmt)), self._max_groups
        ):
            values = rows.read(found)
            for name, (_term, read) in aggregates.items():
                values[name] = read(found[name])
            groups.append(
                build_group(
                    aggregate_meta,
                    paths,
                    values,
                    requested,
                    max_key_rows=self._max_group_key_rows,
                )
            )
        return groups

    @_reading
    async def batch_group_items(
        self,
        query: Any,
        paths: list[Any],
        info: Any,
        model: type,
        *,
        per_group_limit: int,
        order_input: Any | None = None,
        per_group_offset: int = 0,
    ) -> dict[tuple, list[Any]]:
        """Every group's page of rows in one windowed query."""
        from pypika_tortoise import Order
        from pypika_tortoise.analytics import RowNumber

        from strawberry_orm.grouping import key_tuple

        rows = _GroupedRows(self, query, model, paths, info)
        window = RowNumber().over(*rows.values.values())
        for term, _field, descending, nulls in [
            *rows.ordering(query, order_input),
            # Rows that tie on the order would be numbered however the
            # database likes, differently from one page to the next.
            (rows.pk, None, False, None),
        ]:
            if nulls is not None:
                window = window.orderby(_nulls_rank(term, nulls))
            window = window.orderby(term, order=Order.desc if descending else Order.asc)
        # The model's columns one by one: pypika drops a table's other
        # columns, the group values among them, from a select of its star.
        columns = model._meta.fields_db_projection.values()  # type: ignore[attr-defined]
        ranked = rows.stmt.select(
            *(rows.base.field(column) for column in columns),
            *rows.selected(),
            window.as_(_ROW_NUMBER_ALIAS),
        ).as_("_orm_windowed")
        number = ranked.field(_ROW_NUMBER_ALIAS)
        page = (
            rows.query_class.from_(ranked)
            .select(ranked.star)
            .where(
                (number > per_group_offset)
                & (number <= per_group_offset + per_group_limit)
            )
            # Ordered by the row number so each group comes back in the order
            # the window put it in; without it the rows arrive however the
            # database found them and the requested order is lost.
            .orderby(number)
        )

        items_by_key: dict[tuple, list[Any]] = defaultdict(list)
        for found in await rows.execute(page):
            found.pop(_ROW_NUMBER_ALIAS)
            values = rows.read(found)
            for alias in rows.values:
                found.pop(alias)
            items_by_key[key_tuple(paths, values)].append(model._init_from_db(**found))
        return dict(items_by_key)

    @_reading
    async def group_memberships(
        self, query: Any, paths: list[Any], pks: list[Any], info: Any
    ) -> dict[Any, set[tuple]]:
        from strawberry_orm.grouping import key_tuple

        model = query.model
        rows = _GroupedRows(self, query, model, paths, info)
        stmt = rows.stmt.select(rows.pk.as_("_orm_pk"), *rows.selected()).where(
            rows.pk.isin(pks)
        )
        read_pk = model._meta.pk.to_python_value
        found: dict[Any, set[tuple]] = defaultdict(set)
        for row in await rows.execute(stmt):
            found[read_pk(row["_orm_pk"])].add(key_tuple(paths, rows.read(row)))
        return dict(found)

    @_reading
    async def group_counts(
        self, query: Any, key_field: str, info: Any
    ) -> dict[Any, int]:
        """Each group's real total, which the windowed page cannot report."""
        from tortoise.expressions import Subquery
        from tortoise.functions import Count

        # Counted by key, so a scope that joins or groups counts each row once.
        # Inherited ordering would drag non-grouped columns into the statement.
        pk_attr = query.model._meta.pk_attr
        own = query.model.filter(
            **{f"{pk_attr}__in": Subquery(_keyed_rows(query).values(pk_attr))}
        )
        counted = (
            own.group_by(key_field)
            .annotate(**{_COUNT_ALIAS: Count(pk_attr)})
            .values(key_field, _COUNT_ALIAS)
        )
        return {row[key_field]: row[_COUNT_ALIAS] for row in await counted}

    # -- Queryset overrides --------------------------------------------------

    def get_default_queryset(self, model: type, *, limited: bool = True) -> Any:
        qs = model.all()
        if limited and self._default_query_limit is not None:
            qs = qs.limit(self._default_query_limit)
        return qs

    def is_query_object(self, value: Any) -> bool:
        return isinstance(value, QuerySet)

    def is_model_instance(self, value: Any) -> bool:
        return isinstance(value, Model)

    def _relation_target_model(self, model: type, relation: str) -> type | None:
        field = model._meta.fields_map.get(relation)  # type: ignore[attr-defined]
        return getattr(field, "related_model", None) if field is not None else None

    def relation_names(self, model: type) -> set[str]:
        # ``related_model`` is only populated once Tortoise is initialised, so
        # fall back to the field class for schemas built before init.
        fields_map = model._meta.fields_map  # type: ignore[attr-defined]
        return {
            name
            for name, field in fields_map.items()
            if getattr(field, "related_model", None) is not None
            or _relation_kind(field) is not None
        }

    @contextmanager
    def query_probe(self, info: Any) -> Any:
        """Count the statements the default client runs while open."""
        from strawberry_orm.lazy_resolution import QueryProbe

        probe = QueryProbe()
        try:
            # Importing ``connections`` needs an active Tortoise context.
            from tortoise import connections

            client = connections.get("default")
        except Exception:
            yield probe
            return

        counter = _statement_counter(client)
        start = counter[0]
        try:
            yield probe
        finally:
            probe.count = counter[0] - start

    @_reading
    async def count_query(self, query: Any, info: Any) -> int:
        if not query._distinct:
            return await query.count()
        # Tortoise's count drops DISTINCT and would count a join's repeats,
        # so count the rows of the statement itself. Built on a clone: the
        # caller may still cut its page from *query*.
        counted = query._clone()
        counted._choose_db_if_not_chosen()
        counted._make_query()
        inner, values = counted.query.get_parameterized_sql()
        rows = await counted._db.execute_query_dict(
            f"SELECT COUNT(*) AS n FROM ({inner}) _orm_counted", values
        )
        return rows[0]["n"]

    def apply_page(self, query: Any, offset: int, limit: int) -> Any | None:
        prior_offset, prior_limit = query._offset or 0, query._limit
        if prior_limit is not None:
            limit = max(0, min(limit, prior_limit - offset))
        page = _ordered_to_the_row(query)
        return page.offset(prior_offset + offset).limit(limit)

    @_reading
    async def materialize_query(self, query: Any, info: Any) -> list[Any]:
        return _apply_python_ordering(
            list(await query),
            _query_orderings(query),
        )

    # -- Optimizer -----------------------------------------------------------

    _supports_windowed_pages = True

    def optimizer_extension(self, **kwargs: Any) -> type[SchemaExtension]:
        return OptimizerExtension.configure(backend=self, store=self._store)

    def instance_pk(self, instance: Any) -> Any:
        return getattr(instance, "pk", None)

    def query_model(self, query: Any) -> type | None:
        return getattr(query, "model", None)

    @_reading
    async def filter_scoped_pks(
        self, model: type, pks: list[Any], info: Any, *, read_as: Any = None
    ) -> set[Any]:
        queryset = self.apply_type_scope(
            model.filter(pk__in=pks), model, info, read_as=read_as
        )
        return {self.instance_pk(row) for row in await queryset}

    def read_errors(self) -> Any:
        return _read_errors()

    def rows_scope_allows(self, given: Any, scoped: Any) -> Any:
        bounds = _query_bounds(scoped)
        if bounds[0] == 0:
            return _keyed_rows(scoped)
        if bounds not in ((None, None), _query_bounds(given)):
            raise ValueError(SCOPE_LIMIT_REFUSED)
        return scoped

    def _relation_connection_spec(
        self, model: type, field_name: str, relation: str
    ) -> Any:
        from tortoise.fields.relational import BackwardFKRelation

        from strawberry_orm.backends._base import RelationConnectionSpec

        field = model._meta.fields_map.get(relation)  # type: ignore[attr-defined]
        key_field = getattr(field, "relation_field", None)
        # Only a reverse foreign key keeps the parent's key on the related row.
        # A many-to-many hides it in the through table, leaving the window
        # nothing to partition by.
        if not isinstance(field, BackwardFKRelation) or key_field is None:
            return None
        return RelationConnectionSpec(
            model=model,
            field_name=field_name,
            relation=relation,
            related_model=self._relation_target_model(model, relation),
            key_field=key_field,
            # ``to_field=`` points the key at another unique column.
            parent_key=field.to_field_instance.model_field_name,
        )

    def relation_base_query(self, spec: Any, keys: list[Any], info: Any) -> Any:
        qs = spec.related_model.filter(**{f"{spec.key_field}__in": keys})
        restrict = self.relation_scope(
            spec.model, spec.field_name, info, on=spec.relation
        )
        return qs if restrict is None else restrict(qs, info)

    def _make_relation_query_resolver(
        self, model: type, field_name: str, relation: str
    ) -> Any:
        backend = self
        spec = self._relation_connection_spec(model, field_name, relation)

        def resolver(self: Any, info: Any) -> Any:
            from strawberry_orm.batching import take_page

            page = take_page(self, field_name, info)
            if page is not None:
                return page
            qs = spec.related_model.filter(
                **{spec.key_field: spec.key_of(backend, self)}
            )
            restrict = backend.relation_scope(model, field_name, info, on=relation)
            return qs if restrict is None else restrict(qs, info)

        resolver.__name__ = field_name
        return resolver

    def _apply_nested_queryset(
        self,
        qs: Any,
        parent_model: type,
        field_name: str,
        related_model: type,
        info: Any,
    ) -> Any:
        """Re-apply child scoping for nested relation resolvers."""
        get_qs = self._type_querysets.get(related_model)
        if get_qs is not None:
            qs = self.call_row_scope(get_qs, qs, info)

        type_name = self._resolved_type_name(parent_model, info)
        if type_name:
            hints = self._store.get(type_name, field_name)
            if hints and hints.scope is not None:
                qs = self.call_row_scope(hints.scope, qs, info)

        return qs

    def _relation_prefetches(
        self, store: Any, model: type, info: Any, cast: str | None = None
    ) -> dict[str, _PlannedPrefetch]:
        """Plan the relations the selection and its ``using=`` paths need.

        Shared by query optimization and by loading relations onto instances
        the caller already holds, so both apply the same row scoping. *cast*
        is the type the rows are cast to.
        """
        return _PrefetchPlanner(self, store, info).plan(model, cast)

    @_reading
    async def apply_optimizer_hints(
        self,
        store: Any,
        query: Any,
        info: Any,
    ) -> Any:
        orderings = _query_orderings(query)

        try:
            model = query.model
        except AttributeError:
            return _apply_python_ordering(list(await query), orderings)

        from strawberry_orm.lazy_resolution import load_alone

        query = self.apply_type_scope(query, model, info)
        if orderings:
            _remember_query_ordering(query, orderings)

        # Tortoise runs a query's prefetches side by side, each replacing what
        # a relation holds, so the app's own on the query go first.
        results = list(await query)

        plan = self._relation_prefetches(store, model, info)
        if plan:
            with load_alone(results, plan) as alone:
                await _prefetch_onto(
                    model, results, _prefetch_lookups(plan), db=query._db
                )
                await self._finish_prefetches(results, plan, alone)

        return results

    @_reading
    async def load_relations(
        self, store: Any, instances: list[Any], info: Any
    ) -> list[Any]:
        """Eager-load the selected relations onto instances already in memory.

        Prefetching fills the relation caches in place, so scalar values the
        caller is holding - which may be fresher than the database, straight
        out of a mutation - are never overwritten.

        Returns the rows it actually loaded onto, which is empty when the
        selection named no relations.
        """
        # Rows cast to different types are planned apart, each as its own.
        by_model: dict[tuple[type, str | None], list[Any]] = {}
        for instance in instances:
            key = (type(instance), cast_type_name(instance))
            by_model.setdefault(key, []).append(instance)

        from strawberry_orm.lazy_resolution import load_alone

        loaded: list[Any] = []
        for (model, cast), rows in by_model.items():
            plan = self._relation_prefetches(store, model, info, cast)
            if not plan:
                continue
            with load_alone(rows, plan) as alone:
                await _prefetch_onto(model, rows, _prefetch_lookups(plan))
                await self._finish_prefetches(rows, plan, alone)
            loaded.extend(rows)

        return loaded

    async def _finish_prefetches(
        self,
        rows: list[Any],
        plan: dict[str, _PlannedPrefetch],
        alone: Callable[[], bool] = lambda: True,
    ) -> None:
        """Hide scoped-out forward rows, then mark every scoped cache.

        A forward relation is prefetched unscoped: Tortoise clears the parent's
        foreign key column when a filtered prefetch finds nothing, which a later
        save would write back. The rows the scope rejects are dropped from the
        cache here instead, leaving the column alone.

        Any other scoped cache is marked only where every row it holds was read
        by this load's own queryset. *alone* says whether the rows' caches
        still hold this load's rows; once another load crossed it, nothing
        more is marked.
        """
        from strawberry_orm.lazy_resolution import mark_relations_scoped

        for name, load in plan.items():
            if load.scope is not None:
                vouched = (
                    await _hide_scoped_out(rows, name, load)
                    if load.forward
                    else [row for row in rows if _read_by(row, name, load.tag)]
                )
                if alone():
                    mark_relations_scoped(vouched, [name], scope=load.token, held=_held)
            if not load.children:
                continue
            related = _cached_related(rows, name)
            if load.many_to_many and related:
                await _prefetch_onto(
                    load.related_model, related, _prefetch_lookups(load.children)
                )
            await self._finish_prefetches(related, load.children, alone)

    def relation_loaded(self, row: Any, name: str) -> bool:
        from strawberry_orm.lazy_resolution import _tortoise_relation_prefetched

        return bool(_tortoise_relation_prefetched(row, name))

    def relation_holds_scoped(self, row: Any, name: str, token: Any) -> bool:
        from strawberry_orm.lazy_resolution import relation_cache_is_scoped

        return self.relation_loaded(row, name) and relation_cache_is_scoped(
            row, name, scope=token, held=_held
        )

    def held_related(self, rows: list[Any], name: str) -> list[Any]:
        return _cached_related(rows, name)

    @_reading
    async def read_relation_scoped(
        self,
        rows: list[Any],
        model: type,
        name: str,
        restrict: Any,
        token: Any,
        info: Any,
    ) -> None:
        """Prefetch *name* onto *rows* again under *restrict*, and mark it."""
        from strawberry_orm.lazy_resolution import load_alone

        field = model._meta.fields_map[name]  # type: ignore[attr-defined]
        plan = {
            name: _PlannedPrefetch(
                related_model=field.related_model,
                field_cls=_relation_kind(field) or "",
                scope=None if restrict is None else (lambda qs: restrict(qs, info)),
                token=token,
            )
        }
        with load_alone(rows, plan) as alone:
            await _prefetch_onto(model, rows, _prefetch_lookups(plan))
            await self._finish_prefetches(rows, plan, alone)


def _aware(field: Any, value: Any) -> Any:
    """*value*, for *field*, as Tortoise reads it: in the default time zone,
    when time zones are on and it names none.

    Tortoise does the same after a warning quoting the value, a new entry in
    its ``__warningregistry__`` for every datetime or time a client sends.
    """
    from tortoise import fields, timezone

    kind = datetime.time if isinstance(field, fields.TimeField) else datetime.datetime
    if not (
        isinstance(value, kind) and timezone.is_naive(value) and timezone.get_use_tz()
    ):
        return value
    if kind is datetime.time:
        return value.replace(tzinfo=timezone.get_default_timezone())
    return timezone.make_aware(value)


def _zoned_fields(model: type) -> dict[str, Any]:
    """*model*'s fields Tortoise reads in a time zone, by name."""
    from tortoise import fields

    return {
        name: field
        for name, field in model._meta.fields_map.items()  # type: ignore[attr-defined]
        if isinstance(field, fields.DatetimeField | fields.TimeField)
    }


def _aware_values(model: type, values: dict[str, Any]) -> dict[str, Any]:
    """*values* for *model*'s fields, each datetime and time read as Tortoise reads it."""
    fields = _zoned_fields(model)
    return {
        name: _aware(fields[name], value) if name in fields else value
        for name, value in values.items()
    }


def _aware_row(instance: Any) -> None:
    """Read each datetime and time *instance* is about to save as Tortoise reads it."""
    for name, field in _zoned_fields(type(instance)).items():
        value = getattr(instance, name)
        aware = _aware(field, value)
        if aware is not value:
            setattr(instance, name, aware)


def _written_fields(model: type) -> list[str]:
    """The fields a save of a *model* row writes, by name: not its key, nor generated."""
    meta = model._meta  # type: ignore[attr-defined]
    return [
        name
        for name in meta.fields_db_projection
        if name != meta.pk_attr and not meta.fields_map[name].generated
    ]


def _stamped(model: type) -> list[str]:
    """*model*'s fields Tortoise stamps with the time of each save that names them."""
    fields_map = model._meta.fields_map  # type: ignore[attr-defined]
    return [
        name
        for name in _written_fields(model)
        if getattr(fields_map[name], "auto_now", False)
    ]


def _columns(row: Any) -> dict[str, Any]:
    """*row*'s loaded columns a save writes, by field name."""
    held = row.__dict__
    return {name: held[name] for name in _written_fields(type(row)) if name in held}


def _read_for_write(row: Any) -> Any:
    """*row*, read for a write, with what it holds kept to save only what changes."""
    if isinstance(row, Model):
        write_record(row, _columns)
    return row


def _bulk_writable(model: type) -> bool:
    """Whether *model*'s rows can be saved together, as ``save()`` would save each.

    Not where ``save()`` does more than write the row: a model overriding
    it, or a ``pre_save`` or ``post_save`` listener.
    """
    from tortoise.signals import Signals

    if model.save is not Model.save:  # type: ignore[attr-defined]
        return False
    listeners = Model._listeners  # type: ignore[attr-defined]
    return not any(
        listeners.get(signal, {}).get(model)
        for signal in (Signals.pre_save, Signals.post_save)
    )


def _unique_fields(model: type) -> frozenset[str]:
    """The fields of *model* a unique constraint covers, as saves name them."""
    found = _UNIQUE_FIELDS.get(model)
    if found is not None:
        return found
    meta = model._meta  # type: ignore[attr-defined]
    fields_map = meta.fields_map
    relations = meta.fk_fields | meta.o2o_fields
    names = {
        name
        for name in _written_fields(model)
        if getattr(fields_map[name], "unique", False)
    }
    for together in meta.unique_together or ():
        names.update(
            fields_map[name].source_field if name in relations else name
            for name in together
        )
    found = _UNIQUE_FIELDS[model] = frozenset(names)
    return found


_UNIQUE_FIELDS: dict[type, frozenset[str]] = {}

#: The calls a Tortoise client runs a statement with.
_EXECUTES = (
    "execute_query",
    "execute_query_dict",
    "execute_insert",
    "execute_many",
    "execute_script",
)


class _DeferredWrites:
    """The links and updates ``batch_writes`` puts off, written together.

    They are written before the next statement runs on the write's
    transaction, so whatever reads, reads them, and as the write ends.
    """

    def __init__(self) -> None:
        #: Each row to save, whether as ``save_changes`` saves it, and the
        #: fields to write besides.
        self._saves: dict[int, tuple[Any, bool, set[str]]] = {}
        self._saved: dict[tuple[type, Any], int] = {}
        self._links: dict[tuple[int, str], tuple[Any, str, dict[int, Any]]] = {}
        self._flushing = False
        self._failed: BaseException | None = None

    async def save(self, instance: Any, fields: set[str] | None) -> None:
        """Save *instance* as ``save_changes`` would, or only its *fields*."""
        key = (type(instance), instance.pk)
        held = self._saved.get(key)
        if held is not None and held != id(instance):
            # Another object for the same row: each is saved in turn.
            await self.flush()
        _row, full, extra = self._saves.get(id(instance), (instance, False, set()))
        self._saves[id(instance)] = (
            instance,
            full or fields is None,
            extra | (fields or set()),
        )
        self._saved[key] = id(instance)

    def link(self, parent: Any, name: str, child: Any) -> None:
        _parent, _name, children = self._links.setdefault(
            (id(parent), name), (parent, name, {})
        )
        children[id(child)] = child

    def watch(self, client: Any, patched: list[tuple[Any, str]]) -> None:
        """Have *client*, and each transaction opened in it, write what was put off first.

        A transaction a hook opens is written to only once what was put off
        is, so rolling it back cannot take the write's rows with it.
        """
        for name in _EXECUTES:
            original = getattr(client, name, None)
            if original is not None:
                setattr(client, name, self._first(original))
                patched.append((client, name))
        opened = client._in_transaction

        def nested() -> Any:
            context = opened()
            inner = getattr(context, "client", None)
            if inner is not None:
                self.watch(inner, patched)
            return _AfterFlushing(context, self)

        client._in_transaction = nested
        patched.append((client, "_in_transaction"))

    def _first(self, execute: Callable[..., Any]) -> Callable[..., Any]:
        async def run(sql: Any, *args: Any, **kwargs: Any) -> Any:
            if (
                not self._flushing
                and (self._saves or self._links)
                and not inserts_only(sql)
            ):
                await self.flush()
            return await execute(sql, *args, **kwargs)

        return run

    async def flush(self) -> None:
        if self._failed is not None:
            # Raised again: a hook of yours may have caught it.
            raise self._failed
        if self._flushing or not (self._saves or self._links):
            return
        saves, self._saves, self._saved = self._saves, {}, {}
        links, self._links = self._links, {}
        self._flushing = True
        try:
            await _link_together(list(links.values()))
            await _save_together(list(saves.values()))
        except BaseException as exc:
            self._failed = exc
            raise
        finally:
            self._flushing = False


class _AfterFlushing:
    """*context*, a transaction a hook opens, begun once what was put off is written."""

    def __init__(self, context: Any, deferred: _DeferredWrites) -> None:
        self._context = context
        self._deferred = deferred

    async def __aenter__(self) -> Any:
        await self._deferred.flush()
        return await self._context.__aenter__()

    async def __aexit__(self, *exc: Any) -> Any:
        return await self._context.__aexit__(*exc)


async def _link_together(links: list[tuple[Any, str, dict[int, Any]]]) -> None:
    """Add each parent's *links*, as ``add()`` adds them: those of one relation together.

    One read of the links already there, and one insert of the rest, for
    all the parents of a relation, not two for each.
    """
    from pypika_tortoise.queries import Table

    together: dict[tuple[type, str], list[tuple[Any, list[Any]]]] = {}
    for parent, name, children in links:
        together.setdefault((type(parent), name), []).append(
            (getattr(parent, name), list(children.values()))
        )
    for managers in together.values():
        if len(managers) == 1:
            manager, children = managers[0]
            await manager.add(*children)
            continue
        first = managers[0][0]
        field, related = first.field, first.remote_model
        db = related._meta.db
        key_of = type(first.instance)._meta.pk.to_db_value
        related_key_of = related._meta.pk.to_db_value
        wanted = list(
            dict.fromkeys(
                (
                    key_of(manager.instance.pk, manager.instance),
                    related_key_of(child.pk, child),
                )
                for manager, children in managers
                for child in children
            )
        )
        table = Table(field.through, schema=field.through_schema)
        backward, forward = field.backward_key, field.forward_key
        for pairs in _chunks(wanted, _BULK_PARAMETERS // 2):
            query = (
                db.query_class.from_(table)
                .where(table[backward].isin(list(dict.fromkeys(p[0] for p in pairs))))
                .where(table[forward].isin(list(dict.fromkeys(p[1] for p in pairs))))
                .select(backward, forward)
            )
            _, rows = await db.execute_query(*query.get_parameterized_sql())
            there = {
                (key_of(row[backward], None), related_key_of(row[forward], None))
                for row in rows
            }
            missing = [pair for pair in pairs if pair not in there]
            if missing:
                insert = db.query_class.into(table).columns(
                    table[forward], table[backward]
                )
                for parent_key, child_key in missing:
                    insert = insert.insert(child_key, parent_key)
                await db.execute_query(*insert.get_parameterized_sql())


#: The most values one statement of a bulk write binds, well under what
#: SQLite, PostgreSQL and MySQL take.
_BULK_PARAMETERS = 30000


def _bulk_columns(model: type, fields: frozenset[str]) -> bool:
    """Whether ``bulk_update`` writes each of *fields* to the column of that name.

    It names each column by its field, so not a field kept in a column of
    another name.
    """
    fields_map = model._meta.fields_map  # type: ignore[attr-defined]
    return all(fields_map[name].source_field in (None, name) for name in fields)


async def _save_together(saves: list[tuple[Any, bool, set[str]]]) -> None:
    """Save each row as ``save_changes`` would, or only its fields: one ``UPDATE`` for those alike.

    Rows of one model on one connection writing the same fields are updated
    together, and refused, as ``_update_row`` refuses one, if any row's key
    is gone. A row alike no other is saved by ``_update_row`` itself.
    """
    from tortoise import connections
    from tortoise.exceptions import IntegrityError

    groups: dict[tuple[type, str, frozenset[str]], list[tuple[Any, bool]]] = {}
    for row, full, extra in saves:
        fields = frozenset((_fields_to_save(row) if full else set()) | extra)
        model = type(row)
        groups.setdefault((model, _write_connection(model), fields), []).append(
            (row, full)
        )
    for (model, name, fields), alike in groups.items():
        if fields and len(alike) > 1 and _bulk_columns(model, fields):
            db = connections.get(name)
            rows = [row for row, _full in alike]
            # Each field binds a value and the key of every row, then the key again.
            size = _BULK_PARAMETERS // (3 * len(fields))
            await model.bulk_update(  # type: ignore[attr-defined]
                rows, sorted(fields), batch_size=size, using_db=db
            )
            for keys in _chunks(list({row.pk for row in rows}), _BULK_PARAMETERS):
                found = await model.filter(pk__in=keys).using_db(db).count()  # type: ignore[attr-defined]
                if found != len(keys):
                    raise IntegrityError(
                        f"No {model.__name__} row has the key it was read with"
                    )
        else:
            for row, _full in alike:
                if fields:
                    await _update_row(row, set(fields))
        for row, full in alike:
            if full:
                renew_record(row, _columns)


async def save_changes(instance: Any) -> None:
    """Save *instance* as ``AbstractRepo._save`` describes.

    A relation's name, such as ``owner``, saves its key field, ``owner_id``.
    """
    record = read_record(instance)
    if record is None:
        await instance.save()
        return
    fields = _fields_to_save(instance)
    if fields:
        await _update_row(instance, fields)
    renew_record(instance, _columns)


def _fields_to_save(instance: Any) -> set[str]:
    """The fields ``save_changes`` writes of *instance*, a row a write read."""
    record = read_record(instance)
    assert record is not None
    meta = instance._meta
    relations = meta.fk_fields | meta.o2o_fields
    names = {
        meta.fields_map[name].source_field if name in relations else name
        for name in record.names
    }
    fields = record.changed(_columns(instance))
    fields.update(name for name in _written_fields(type(instance)) if name in names)
    fields.update(_stamped(type(instance)))
    return fields


async def _update_row(row: Any, fields: set[str]) -> None:
    """Write *fields* of *row* with an ``UPDATE``, refused once no row has its key.

    Tortoise never inserts a row it has saved, nor says when an update matched
    no row; its ``force_update`` goes by the count the database reports, which
    on MySQL leaves out a row the update matched but did not change.
    """
    from tortoise import connections
    from tortoise.exceptions import IntegrityError

    model = type(row)
    db = connections.get(_write_connection(model))
    await row.save(using_db=db, update_fields=sorted(fields))
    if not await model.filter(pk=row.pk).using_db(db).exists():
        raise IntegrityError(f"No {model.__name__} row has the key it was read with")


class _TortoiseUpsertOps:
    """The calls :class:`~strawberry_orm.upserts.UpsertWriter` makes.

    A call that needs I/O returns an awaitable for the async driver to await.
    """

    def __init__(self, info: Any, *, defer: bool = False) -> None:
        self._info = info
        #: ``batch_writes``: the writes put off until a statement runs.
        self._deferred = _DeferredWrites() if defer else None

    # -- Repo-backed reads and writes ----------------------------------------

    async def find(self, repo: Any, model: type, query: dict[str, Any]) -> Any:
        return _read_for_write(
            await repo.find_for_upsert_async(
                model, _aware_values(model, query), self._info
            )
        )

    async def get(self, repo: Any, model: type, pk: Any) -> Any:
        return _read_for_write(await repo._get_async(model, pk, self._info))

    async def find_many(
        self, repo: Any, model: type, lookups: list[dict[str, Any]]
    ) -> list[list[Any] | None]:
        found = await repo.find_many_for_upsert_async(
            model, [_aware_values(model, lookup) for lookup in lookups], self._info
        )
        return [
            rows if rows is None else [_read_for_write(row) for row in rows]
            for rows in found
        ]

    async def get_many(self, repo: Any, model: type, pks: list[Any]) -> list[Any]:
        rows = await repo._get_many_async(model, pks, self._info)
        return [_read_for_write(row) for row in rows]

    def create(self, repo: Any, model: type, data: dict[str, Any]) -> Any:
        return repo._create_async(model, _aware_values(model, data), self._info)

    def save(self, repo: Any, instance: Any, names: Iterable[str]) -> Any:
        """Save *instance*, on which the write set the attributes *names*."""
        write_record(instance, _columns).names.update(names)
        _aware_row(instance)
        deferred = self._deferred
        if (
            deferred is not None
            and not _overrides(repo, "_save")
            and not _overrides(repo, "_save_async")
            and _bulk_writable(type(instance))
            and not _unique_fields(type(instance)) & _fields_to_save(instance)
        ):
            return deferred.save(instance, None)
        return repo._save_async(instance, self._info)

    # -- batch_writes --------------------------------------------------------

    def is_pending(self, value: Any) -> bool:
        """Never: Tortoise inserts each row as it is created."""
        return False

    async def flush(self) -> None:
        """Write what ``batch_writes`` put off."""
        if self._deferred is not None:
            await self._deferred.flush()

    @asynccontextmanager
    async def deferring(self, client: Any) -> Any:
        """Write what was put off before any statement runs on *client*, and at the end.

        *client* is the write's transaction; a transaction a hook opens in it
        is one too. So every read, the write's own and its hooks', sees what
        was put off, as on a session that autoflushes.
        """
        deferred = self._deferred
        if deferred is None:
            yield
            return
        patched: list[tuple[Any, str]] = []
        deferred.watch(client, patched)
        try:
            yield
            await deferred.flush()
        finally:
            for target, name in patched:
                target.__dict__.pop(name, None)

    def delete(self, repo: Any, instance: Any) -> Any:
        return repo._delete_async(instance, self._info)

    async def cascaded(self, row: Any) -> list[Any]:
        """The rows deleting *row* deletes with it.

        Tortoise leaves a foreign key's ``on_delete`` to the database, which
        deletes the rows whose ``CASCADE`` key points at a deleted row.
        """
        from tortoise.fields import CASCADE

        seen = {(type(row), row.pk)}
        found: list[Any] = []
        pending = [row]
        while pending:
            current = pending.pop()
            meta = current._meta
            for name in sorted(meta.backward_fk_fields | meta.backward_o2o_fields):
                relation = meta.fields_map[name]
                key = relation.related_model._meta.fields_map[relation.relation_field]
                if (
                    key.reference.on_delete != CASCADE
                    or not key.reference.db_constraint
                ):
                    continue
                target = getattr(current, relation.to_field_instance.model_field_name)
                query = relation.related_model.filter(
                    **{relation.relation_field: target}
                )
                for other in await query:
                    if (type(other), other.pk) not in seen:
                        seen.add((type(other), other.pk))
                        found.append(other)
                        pending.append(other)
        return found

    def check_constraints(self) -> None:
        """Nothing to do: Tortoise's foreign keys are checked as each statement runs."""
        return None

    # -- Relations -----------------------------------------------------------

    def load_attr(self, instance: Any, name: str) -> Any:
        return getattr(instance, name)

    def init_collection(self, instance: Any, name: str) -> None:
        return None

    def link(self, parent: Any, spec: Any, child: Any) -> Any:
        deferred = self._deferred
        if spec.relation_mode == "reverse_fk":
            if self._is_child(parent, spec, child):
                return None
            setattr(child, spec.remote_attr, parent)
            fields = self._key_fields(spec, child)
            if (
                deferred is not None
                and _bulk_writable(type(child))
                and not _unique_fields(type(child)) & fields
            ):
                return deferred.save(child, fields)
            return self._save_key(spec, child)
        if deferred is not None:
            return deferred.link(parent, spec.name, child)
        return getattr(parent, spec.name).add(child)

    def unlink(self, parent: Any, spec: Any, child: Any) -> Any:
        if spec.relation_mode == "reverse_fk":
            setattr(child, spec.remote_attr, None)
            return self._save_key(spec, child)
        return getattr(parent, spec.name).remove(child)

    def link_model(self, parent: Any, spec: Any) -> type | None:
        """The model mapping many-to-many relation *spec*'s ``through`` table, if any."""
        from tortoise import Tortoise

        through = type(parent)._meta.fields_map[spec.name].through
        for models in Tortoise.apps.values():
            for model in models.values():
                if model._meta.db_table == through:
                    return model
        return None

    def link_values(self, parent: Any, spec: Any, child: Any) -> dict[str, Any]:
        """The values of the ``through`` row linking *child* to *parent*, by field."""
        field = type(parent)._meta.fields_map[spec.name]
        columns = {
            column: name
            for name, column in self.link_model(
                parent, spec
            )._meta.fields_db_projection.items()
        }
        return {
            columns[field.backward_key]: parent.pk,
            columns[field.forward_key]: child.pk,
        }

    def link_rows(self, parent: Any, spec: Any, child: Any) -> Any:
        """The ``through`` rows linking *child* to *parent*."""
        link = self.link_model(parent, spec)
        return link.filter(**self.link_values(parent, spec, child))

    def _save_key(self, spec: Any, child: Any) -> Any:
        """Save the key *child* points back along *spec* with, and its stamped fields."""
        return _update_row(child, self._key_fields(spec, child))

    def _key_fields(self, spec: Any, child: Any) -> set[str]:
        """The fields saving *child*'s key along *spec* writes."""
        return {self._foreign_key(spec).source_field, *_stamped(type(child))}

    def is_member(self, parent: Any, spec: Any, child: Any) -> Any:
        if spec.relation_mode == "reverse_fk":
            return self._is_child(parent, spec, child)
        return getattr(parent, spec.name).filter(pk=child.pk).exists()

    def previous_parent(self, parent: Any, spec: Any, child: Any) -> Any:
        """The other row whose reverse foreign key relation holds *child*, if any."""
        if spec.relation_mode != "reverse_fk" or self._is_child(parent, spec, child):
            return None
        if getattr(child, self._foreign_key(spec).source_field) is None:
            return None
        return getattr(child, spec.remote_attr)

    def back_reference(
        self, parent_model: type, spec: Any
    ) -> tuple[str | None, str | None]:
        """The attribute and foreign key column a nested child points back with."""
        return spec.remote_attr, self._foreign_key(spec).source_field

    def parent_scope(self, parent: Any, spec: Any) -> dict[str, Any]:
        if spec.relation_mode != "reverse_fk":
            return {}
        foreign_key = self._foreign_key(spec)
        target = foreign_key.to_field_instance.model_field_name
        return {foreign_key.source_field: getattr(parent, target)}

    def parent_assignment(self, parent: Any, spec: Any) -> dict[str, Any]:
        if spec.relation_mode != "reverse_fk":
            return {}
        return {spec.remote_attr: parent}

    # -- Keys ----------------------------------------------------------------

    def pk_value(self, instance: Any) -> Any:
        return instance.pk

    def coerce_pk(self, model: type, value: Any) -> Any:
        from strawberry_orm.upserts import UpsertValidationError

        if not isinstance(value, str):
            return value
        try:
            return key_in_range(model._meta.pk.to_python_value(value))  # type: ignore[attr-defined]
        except (TypeError, ValueError):
            raise UpsertValidationError(f"{quoted(value)} is not a valid id") from None

    # -- Internals -----------------------------------------------------------

    @staticmethod
    def _foreign_key(spec: Any) -> Any:
        return spec.related_model._meta.fields_map[spec.remote_attr]

    def _is_child(self, parent: Any, spec: Any, child: Any) -> bool:
        return all(
            getattr(child, child_key) == value
            for child_key, value in self.parent_scope(parent, spec).items()
        )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _make_tortoise_to_one_resolver(
    backend: Any,
    fname: str,
    rel_model: type,
    return_ann: Any,
) -> Any:
    """Create a field for a to-one relation, scoped at resolve time.

    A scoped-out row reads as absent, matching what the optimizer produces
    when its scoped load finds nothing on the other end.
    """

    async def resolver(self: Any, info: Any) -> Any:
        from strawberry_orm.lazy_resolution import (
            _tortoise_relation_prefetched,
            relation_cache_is_scoped,
        )

        restrict = backend.relation_scope(type(self), fname, info)
        if restrict is None or (
            _tortoise_relation_prefetched(self, fname)
            and relation_cache_is_scoped(
                self,
                fname,
                scope=backend._field_scope(type(self), fname, info),
                held=_held,
            )
        ):
            related = getattr(self, fname, None)
            with _read_errors():
                return await related if inspect.isawaitable(related) else related

        field = type(self)._meta.fields_map[fname]
        target = field.to_field_instance.model_field_name
        if _relation_kind(field) in _FORWARD_REL_TYPES:
            key, value = target, getattr(self, field.source_field, None)
        else:
            # A reverse one-to-one: the key is on the related row.
            key, value = field.relation_field, getattr(self, target)
        if value is None:
            return None
        with _read_errors():
            return await restrict(rel_model.filter(**{key: value}), info).first()

    resolver.__name__ = fname
    resolver.__annotations__ = {
        "info": strawberry.types.Info,
        "return": return_ann,
    }
    return strawberry.field(resolver=reads_relation(resolver, fname))


def _make_tortoise_rel_resolver(
    backend: Any,
    fname: str,
    rel_model: type,
    filter_type: Any,
    order_type: Any,
) -> Any:
    """Create a Strawberry field for a Tortoise relation with filter/order."""

    info_type = strawberry.types.Info

    def _prefetched(self: Any, info: Any) -> list[Any] | None:
        """The rows the optimizer already loaded and scoped, if it did."""
        from strawberry_orm.lazy_resolution import relation_cache_is_scoped

        rel_value = getattr(self, fname, None)
        if not getattr(rel_value, "_fetched", False):
            return None
        if not relation_cache_is_scoped(
            self, fname, scope=backend._field_scope(type(self), fname, info), held=_held
        ) and (backend.relation_scope(type(self), fname, info) is not None):
            return None
        return list(rel_value.related_objects)

    def _build_qs(self: Any, info: Any) -> Any:
        rel_value = getattr(self, fname)
        qs = (
            rel_value.all()
            if hasattr(rel_value, "all")
            else rel_model.filter(pk__in=[item.id for item in list(rel_value)])
        )
        return backend._apply_nested_queryset(qs, type(self), fname, rel_model, info)

    async def _read(qs: Any, info: Any) -> list[Any]:
        with _read_errors():
            rows = list(await qs)
        rows = _apply_python_ordering(rows, _query_orderings(qs))
        # New rows: nothing loaded the relations below them, ``using=``
        # paths included, which a field would otherwise find missing.
        await backend.load_relations(backend._store, rows, info)
        return rows

    if filter_type and order_type:

        async def resolver(
            self: Any, info: Any, filter: Any = None, order: Any = None
        ) -> Any:
            if filter is None and order is None:
                cached = _prefetched(self, info)
                if cached is not None:
                    return cached
            qs = _build_qs(self, info)
            if filter is not None:
                qs = backend.apply_filters(qs, filter, rel_model, info=info)
            if order is not None:
                qs = backend.apply_ordering(qs, order, rel_model, info=info)
            return await _read(qs, info)

        resolver.__annotations__ = {
            "info": info_type,
            "filter": filter_type | None,
            "order": list[order_type] | None,
        }
    elif filter_type:

        async def resolver(self: Any, info: Any, filter: Any = None) -> Any:
            if filter is None:
                cached = _prefetched(self, info)
                if cached is not None:
                    return cached
            qs = _build_qs(self, info)
            if filter is not None:
                qs = backend.apply_filters(qs, filter, rel_model, info=info)
            return await _read(qs, info)

        resolver.__annotations__ = {
            "info": info_type,
            "filter": filter_type | None,
        }
    else:

        async def resolver(self: Any, info: Any, order: Any = None) -> Any:
            if order is None:
                cached = _prefetched(self, info)
                if cached is not None:
                    return cached
            qs = _build_qs(self, info)
            if order is not None:
                qs = backend.apply_ordering(qs, order, rel_model, info=info)
            return await _read(qs, info)

        resolver.__annotations__ = {
            "info": info_type,
            "order": list[order_type] | None,
        }

    return strawberry.field(resolver=reads_relation(resolver, fname))


# ---------------------------------------------------------------------------
# Filter translation
# ---------------------------------------------------------------------------

_LOOKUP_TO_TORTOISE: dict[str, str] = {
    "exact": "",
    "neq": "__not",
    "gt": "__gt",
    "gte": "__gte",
    "lt": "__lt",
    "lte": "__lte",
    "contains": "__contains",
    "i_contains": "__icontains",
    "starts_with": "__startswith",
    "i_starts_with": "__istartswith",
    "ends_with": "__endswith",
    "i_ends_with": "__iendswith",
}

#: How a count within each bound is told, and one outside it.
_COUNT_WITHIN = {b: _LOOKUP_TO_TORTOISE[b] for b in COUNT_BOUNDS}
_COUNT_OUTSIDE = {
    "exact": "__not",
    "gte": "__lt",
    "lte": "__gt",
    "gt": "__lte",
    "lt": "__gte",
}


def _tortoise_relation_scope_q(
    backend: Any, model: type | None, relation: str, info: Any
) -> Any | None:
    """``Q`` on rows of *model* restricting *relation* to the rows its scoping allows.

    Covers both the related type's ``scope_rows`` and any ``scope=`` on this
    edge, so a filter cannot reach rows the read path hides.
    """
    if backend is None or model is None:
        return None
    get_qs = backend.relation_scope(model, relation, info)
    if get_qs is None:
        return None
    from tortoise.expressions import Q, Subquery

    related = backend._relation_target_model(model, relation)
    pk_attr = related._meta.pk_attr
    scoped = _keyed_rows(get_qs(related.all(), info))
    return Q(**{f"{relation}__{pk_attr}__in": Subquery(scoped.values(pk_attr))})


def _tortoise_matching_rows(model: Any, clause: Any, prefix: str) -> Any:
    """``Q`` for the rows of *model* that *clause* matches, tested on their key.

    A condition on related rows is answered in a subquery of its own, and
    the row is kept by its key, which is never ``NULL``. Joined straight, a
    row with no related row reads ``NULL``, which a negation leaves out,
    while one whose related row is hidden reads as a miss, which it keeps.
    """
    from tortoise.expressions import Q, Subquery

    pk_attr = model._meta.pk_attr
    matching = model.filter(_tortoise_checked_q(model, clause)).values(pk_attr)
    return Q(**{f"{prefix}{pk_attr}__in": Subquery(matching)})


def _tortoise_has_related(
    backend: Any, model: type, relation: str, info: Any, prefix: str
) -> Any:
    """``Q`` for rows of *model* with a related row through *relation*.

    Tested on the row's key, so the join a to-many relation needs does not
    repeat rows, and a related row the related type hides does not count.
    """
    from tortoise.expressions import Q, Subquery

    pk_attr = model._meta.pk_attr  # type: ignore[attr-defined]
    related = backend._relation_target_model(model, relation)
    related_pk = related._meta.pk_attr
    get_qs = backend.relation_scope(model, relation, info)
    if get_qs is None:
        having = {f"{relation}__{related_pk}__isnull": False}
    else:
        visible = _keyed_rows(get_qs(related.all(), info)).values(related_pk)
        having = {f"{relation}__{related_pk}__in": Subquery(visible)}
    owners = model.filter(**having).values(pk_attr)  # type: ignore[attr-defined]
    return Q(**{f"{prefix}{pk_attr}__in": Subquery(owners)})


def _tortoise_count_q(
    backend: Any,
    model: Any,
    relation: str,
    info: Any,
    where: Any,
    bounds: dict[str, int],
    prefix: str,
) -> Any:
    """``Q`` on how many rows of a to-many *relation* match *where*.

    The related rows that match and the scope allows are counted by parent in
    a subquery, which has no group for a parent with none. So where none is
    within *bounds*, the parents matched are those not in a group outside them.
    """
    from tortoise.expressions import Q, Subquery
    from tortoise.functions import Count

    related = backend._relation_target_model(model, relation)
    related_pk = related._meta.pk_attr
    kept = []
    if where is not None:
        kept.append(related.filter(_tortoise_checked_q(related, where)))
    get_qs = backend.relation_scope(model, relation, info)
    if get_qs is not None:
        kept.append(_keyed_rows(get_qs(related.all(), info)))
    field = model._meta.fields_map[relation]
    if _relation_kind(field) == "BackwardFKRelation":
        # Grouped by the key the related rows hold, without joining the parent.
        parent_key = field.to_field_instance.model_field_name
        group_key, counted, source = field.relation_field, related_pk, related
    else:
        parent_key = group_key = model._meta.pk_attr
        counted, source = f"{relation}__{related_pk}", model
    conditions = [Q(**{f"{key}__isnull": False}) for key in (group_key, counted)]
    conditions += [
        Q(**{f"{counted}__in": Subquery(rows.values(related_pk))}) for rows in kept
    ]

    none_matches = all(COUNT_BOUNDS[bound](0, value) for bound, value in bounds.items())
    suffixes = _COUNT_OUTSIDE if none_matches else _COUNT_WITHIN
    having = Q(
        *(Q(**{f"_orm_count{suffixes[b]}": value}) for b, value in bounds.items()),
        join_type=Q.OR if none_matches else Q.AND,
    )
    groups = (
        source.filter(*conditions)
        .annotate(_orm_count=Count(counted, distinct=True))
        .group_by(group_key)
        .filter(having)
        .values(group_key)
    )
    pk_attr = model._meta.pk_attr
    if parent_key != pk_attr:
        # A key other than the primary one can be NULL, which is neither in the
        # groups nor out of them, so the parents are told by their own key.
        groups = model.filter(**{f"{parent_key}__in": Subquery(groups)}).values(pk_attr)
    clause = Q(**{f"{prefix}{pk_attr}__in": Subquery(groups)})
    if none_matches:
        clause = ~clause
    if prefix:
        # Reached through a to-one that leads nowhere, there is no parent to
        # count for, and NULL would leave the row out of a negation as well.
        clause = Q(**{f"{prefix}{pk_attr}__isnull": False}) & clause
    return clause


class _RowQ(Q):
    """A condition written in pypika, on the table its row is read from.

    Tortoise has no way to say in a ``Q`` that a subquery reads a row of the
    query around it, nor to filter a table under another name, so what needs
    either is built once Tortoise resolves the condition and hands the table.
    """

    __slots__ = ("_build",)

    def __init__(self, build: Callable[[Any], Any]) -> None:
        super().__init__()
        self._build = build

    def __bool__(self) -> bool:
        return True

    def resolve(self, resolve_context: Any) -> Any:
        from tortoise.query_utils import QueryModifier

        return QueryModifier(where_criterion=self._build(resolve_context.table))


class _Nested(Criterion):  # type: ignore[misc]
    """A pypika *query* as one term of another, after *keyword* if it has one."""

    def __init__(self, query: Any, keyword: str = "") -> None:
        super().__init__()
        self.query = query
        self.keyword = keyword

    def get_sql(self, ctx: Any) -> str:
        return f"{self.keyword}({self.query.get_sql(ctx.copy(subquery=False))})"


def _tortoise_dialect(model: Any) -> str:
    return model._meta.db.capabilities.dialect


def _tortoise_column(table: Any, model: Any, name: str) -> Any:
    """*model*'s column *name* on *table*, as a value the database compares."""
    field = model._meta.fields_map[name]
    term = table[model._meta.fields_db_projection[name]]
    # SQLite keeps a decimal as text.
    cast = field.get_for_dialect(_tortoise_dialect(model), "function_cast")
    return term if cast is None else cast(field, term)


def _tortoise_related(
    backend: Any, row: FilterRow, relation: str, info: Any, where: Any
) -> tuple[Any, Any]:
    """The rows *relation* leads to from the row *row* came from, and their table.

    A pypika query, still to be told what to select, of the rows matching
    *where* that the relation's scoping allows. Their table has a name of its
    own, by how deep the hop is, so a condition further in can name it, or a
    table it shares its model with. *row* is given the table as its source.
    """
    from tortoise.expressions import ResolveContext, Subquery

    related = row.model
    outer = row.outer.source  # type: ignore[union-attr]
    model = row.outer.model  # type: ignore[union-attr]
    meta = related._meta
    name = f"_orm_{row.depth}"
    table = Table(meta.db_table, schema=meta.schema, alias=name)
    row.source = table
    field = model._meta.fields_map[relation]
    kind = _relation_kind(field)
    key = table[meta.db_pk_column]
    if kind == "ManyToManyFieldInstance":
        through = Table(field.through, schema=field.through_schema, alias=f"{name}_via")
        linked = (
            meta.db.query_class.from_(through)
            .select(through[field.forward_key])
            .where(through[field.backward_key] == outer[model._meta.db_pk_column])
        )
        joined = key.isin(_Nested(linked))
    else:
        far = field.to_field_instance
        far_column = far.source_field or far.model_field_name
        if kind in _FORWARD_REL_TYPES:
            near = model._meta.fields_db_projection[field.source_field]
            joined = table[far_column] == outer[near]
        else:
            joined = table[field.relation_source_field] == outer[far_column]
    rows = meta.db.query_class.from_(table).where(joined)
    get_qs = backend.relation_scope(model, relation, info)
    if get_qs is not None:
        visible = _keyed_rows(get_qs(related.all(), info)).values(meta.pk_attr)
        rows = rows.where(key.isin(Subquery(visible)))
    if where is not None:
        # Joins nothing: past a hop built here, so is every other one.
        matching = where.resolve(
            ResolveContext(
                model=related, table=table, annotations={}, custom_filters={}
            )
        )
        rows = rows.where(matching.where_criterion)
    return rows, table


def _tortoise_exists_q(
    backend: Any, row: FilterRow, relation: str, info: Any, where: Any
) -> Any:
    """``Q`` on a row *relation* leads to matching *where*."""

    def build(table: Any) -> Any:
        row.outer.source = table  # type: ignore[union-attr]
        rows, related = _tortoise_related(backend, row, relation, info, where)
        key = related[row.model._meta.db_pk_column]
        return _Nested(rows.select(key), "EXISTS ")

    return _RowQ(build)


def _tortoise_correlated_count_q(
    backend: Any,
    row: FilterRow,
    relation: str,
    info: Any,
    where: Any,
    bounds: dict[str, int],
) -> Any:
    """:func:`_tortoise_count_q`, for a *where* that reads the parent's row."""
    from pypika_tortoise.functions import Count

    def build(table: Any) -> Any:
        row.outer.source = table  # type: ignore[union-attr]
        rows, _ = _tortoise_related(backend, row, relation, info, where)
        counted = _Nested(rows.select(Count("*")))
        return Criterion.all(
            [COUNT_BOUNDS[bound](counted, value) for bound, value in bounds.items()]
        )

    return _RowQ(build)


_COMPARE_OPERATORS: dict[str, Callable[[Any, Any], Any]] = {
    **COUNT_BOUNDS,
    "neq": operator.ne,
}


def _tortoise_passes(value: Any, test: str, given: Any) -> Any:
    """Whether *value*, a term, passes one *test* of a lookup."""
    if test == "is_null":
        return value.isnull() if given else value.notnull()
    if test == "in_list":
        return value.isin(given)
    if test == "not_in_list":
        # ``notin`` sets a flag that negating it again leaves as it is.
        return Not(value.isin(given))
    if test == "range":
        return value.between(*given)
    return _COMPARE_OPERATORS[test](value, given)


def _tortoise_aggregate_q(
    backend: Any,
    row: FilterRow,
    relation: str,
    info: Any,
    where: Any,
    bounds: list[Any],
) -> Any:
    """``Q`` on what each of *bounds* reads over the rows of a to-many *relation*."""
    from pypika_tortoise import functions

    aggregates = {
        "sum": functions.Sum,
        "avg": functions.Avg,
        "median": _Median,
        "min": functions.Min,
        "max": functions.Max,
    }

    def build(table: Any) -> Any:
        row.outer.source = table  # type: ignore[union-attr]
        rows, related = _tortoise_related(backend, row, relation, info, where)
        passed = []
        for bound in bounds:
            field = row.model._meta.fields_map[bound.column]
            column = _tortoise_column(related, row.model, bound.column)
            value: Any = _Nested(rows.select(aggregates[bound.function](column)))
            if bound.function == "sum":
                value = functions.Coalesce(value, 0)
            read = partial(
                _tortoise_bound_value,
                field=field if bound.function in EXTREME_AGGREGATES else None,
            )
            for test, given in bound.tests:
                if test == "range":
                    given = (read(given.start), read(given.end))
                elif isinstance(given, list):
                    given = [read(item) for item in given]
                elif test != "is_null":
                    given = read(given)
                passed.append(_tortoise_passes(value, test, given))
        return Criterion.all(passed)

    return _RowQ(build)


def _tortoise_bound_value(value: Any, field: Any) -> Any:
    """*value*, a bound's, as the database compares it with what it bounds.

    With *field*, the value is one of that column's. A total or an average is
    a number of no column, which a driver would bind as the integer it sees
    compared.
    """
    from pypika_tortoise.functions import Cast
    from pypika_tortoise.terms import ValueWrapper

    if field is None:
        return Cast(ValueWrapper(float(value)), "DOUBLE PRECISION")
    if isinstance(value, str):
        return ValueWrapper(field.to_db_value(field.to_python_value(value), None))
    return ValueWrapper(value)


def _tortoise_compare_q(comparison: Comparison, dialect: str) -> Any:
    """``Q`` on a column passing each test *comparison* makes of it."""
    left = comparison.column

    def build(table: Any) -> Any:
        left.row.source = table
        passed = []
        for test, operand in comparison.tests:
            of = operand.column
            right = _tortoise_column(of.row.source, of.row.model, of.name)
            value = _tortoise_column(table, left.row.model, left.name)
            # A date tested against a datetime is read as the start of its day.
            as_datetime = DATETIME in (left.kind, operand.kind)
            if operand.times is not None:
                right = right * _tortoise_number(operand.times)
            if operand.plus is not None and not isinstance(
                operand.plus, datetime.timedelta
            ):
                right = right + _tortoise_number(operand.plus)
            else:
                right = _tortoise_moved(
                    right, of.kind, operand.plus, as_datetime, dialect
                )
            value = _tortoise_moved(value, left.kind, None, as_datetime, dialect)
            passed.append(_COMPARE_OPERATORS[test](value, right))
        return Criterion.all(passed)

    return _RowQ(build)


def _refuse_moving_dates(comparison: Comparison, dialect: str) -> None:
    """Raise for a duration added on a database there is no SQL here to add it on."""
    if dialect not in ("postgres", "sqlite") and any(
        isinstance(operand.plus, datetime.timedelta) for _, operand in comparison.tests
    ):
        raise ValueError(
            f"Adding a duration in a filter is supported on PostgreSQL and "
            f"SQLite, not {dialect}."
        )


def _tortoise_number(value: Any) -> Any:
    """*value* to work into a column, typed, as the driver cannot tell its type."""
    from pypika_tortoise.functions import Cast
    from pypika_tortoise.terms import ValueWrapper

    kind = {int: "BIGINT", float: "DOUBLE PRECISION"}.get(type(value), "NUMERIC")
    return Cast(ValueWrapper(value), kind)


def _tortoise_moved(
    term: Any,
    kind: str,
    by: datetime.timedelta | None,
    as_datetime: bool,
    dialect: str,
) -> Any:
    """*term*, of *kind*, moved *by* a duration, or as it is.

    SQLite keeps a date and a datetime as text, compared as text, so there a
    date read *as_datetime* is given a time, and a moved one is written as the
    column's own values are, down to the fraction of a second and the offset.
    """
    from pypika_tortoise.functions import Function
    from pypika_tortoise.terms import LiteralValue
    from tortoise.timezone import get_use_tz

    seconds = None if by is None else by.days * 86_400 + by.seconds
    if dialect == "sqlite":
        if kind == DATE and as_datetime:
            start = " 00:00:00+00:00" if get_use_tz() else " 00:00:00"
            term = _Joined(term, LiteralValue(f"'{start}'"))
        if seconds is None:
            return term
        if not as_datetime:
            move = LiteralValue(f"'{by.days:+d} days'")  # type: ignore[union-attr]
            return Function("STRFTIME", LiteralValue("'%Y-%m-%d'"), term, move)
        whole = Function(
            "STRFTIME",
            LiteralValue("'%Y-%m-%d %H:%M:%S'"),
            Function("SUBSTR", term, LiteralValue("1"), LiteralValue("19")),
            LiteralValue(f"'{seconds:+d} seconds'"),
        )
        return _Joined(whole, Function("SUBSTR", term, LiteralValue("20")))
    if by is None:
        return term
    # Whole days are added as days, which a change of the clocks can lengthen.
    length = f"{by.days} days {by.seconds} seconds"
    return term + LiteralValue(f"INTERVAL '{length}'")


class _Joined(Term):  # type: ignore[misc]
    """Two texts as one, or ``NULL`` when either is."""

    def __init__(self, left: Any, right: Any) -> None:
        super().__init__()
        self.left = left
        self.right = right

    def get_sql(self, ctx: Any) -> str:
        return f"({self.left.get_sql(ctx)} || {self.right.get_sql(ctx)})"


class _NotQ(Q):
    """*condition* negated, also when it is itself a ``NOT IN``.

    pypika keeps a ``NOT IN`` as a flag on the ``IN``, which negating it again
    sets once more rather than clears, so ``~`` would leave it as it is.
    """

    __slots__ = ()

    def __init__(self, condition: Q) -> None:
        super().__init__(condition)

    def resolve(self, resolve_context: Any) -> Any:
        from tortoise.query_utils import QueryModifier

        resolved = self.children[0].resolve(resolve_context)
        criterion = resolved.where_criterion
        if getattr(criterion, "_is_negated", False):
            return QueryModifier(where_criterion=Not(criterion), joins=resolved.joins)
        return ~resolved


def _build_tortoise_filter(
    filter_input: Any,
    *,
    query: Any = None,
    model: type | None = None,
    info: Any = None,
    backend: Any = None,
    max_depth: int = 10,
    max_branches: int = 50,
    enable_regex: bool = False,
    max_in_list_size: int = 500,
    _depth: int = 0,
    _prefix: str = "",
    _on_query: bool = True,
    _row: FilterRow | None = None,
    _apart: bool = False,
) -> tuple[Any, Any]:
    """Return ``(Q_clause | None, query)``.

    A ``@filter_field`` narrows *query* itself only while the filter so far
    is a plain AND at the top (``_on_query``). Anywhere else - under
    ``not:``, ``any:``, ``oneOf:`` or ``object:`` - it becomes a clause.
    *_row* is the row the filter is about, for a comparison further in to
    read, and *_apart* whether it is read in a subquery of its own, which
    names its table and so joins no other.
    """

    if _depth > max_depth:
        raise ValueError(f"Filter nesting exceeds maximum depth of {max_depth}")

    if filter_input is None or filter_input is strawberry.UNSET:
        return None, query

    fields = filter_input.__class__.__dataclass_fields__
    custom_filters = getattr(type(filter_input), "_custom_filters", {})
    custom_filter_keys = frozenset(custom_filters.keys())
    row = _row or FilterRow(type(filter_input), model)
    recurse_kw = dict(
        query=query,
        model=model,
        info=info,
        backend=backend,
        max_depth=max_depth,
        max_branches=max_branches,
        enable_regex=enable_regex,
        max_in_list_size=max_in_list_size,
        _depth=_depth + 1,
        _prefix=_prefix,
        _on_query=False,
        _row=row,
        _apart=_apart,
    )

    for key in fields:
        val = getattr(filter_input, key)
        if val is strawberry.UNSET or val is None:
            continue

        if key == "is_null":
            if not _prefix:
                from strawberry_orm.backends._base import (
                    _FILTER_RELATION_PRESENCE_ERROR,
                )

                raise ValueError(_FILTER_RELATION_PRESENCE_ERROR)
            rel_name = _prefix.removesuffix("__")
            return Q(**{f"{rel_name}_id__isnull": val}), query
        elif is_count_arm(filter_input, key):
            raise ValueError(COUNT_MISPLACED)
        elif is_aggregate_arm(filter_input, key):
            raise ValueError(AGGREGATE_MISPLACED)
        elif is_compare_arm(filter_input, key):
            comparison = read_comparison(val, row, info)
            dialect = _tortoise_dialect(model)
            _refuse_moving_dates(comparison, dialect)
            return _tortoise_compare_q(comparison, dialect), query
        elif key == "field":
            clause = _build_tortoise_field_clause(
                val,
                prefix=_prefix,
                enable_regex=enable_regex,
                max_in_list_size=max_in_list_size,
            )
            return clause, query
        elif key == "object":
            obj_fields = val.__class__.__dataclass_fields__
            for rel_name in obj_fields:
                nested_filter = getattr(val, rel_name)
                if nested_filter is strawberry.UNSET or nested_filter is None:
                    continue
                kind = (
                    _relation_kind(model._meta.fields_map.get(rel_name))  # type: ignore[attr-defined]
                    if model is not None
                    else None
                )
                # Traversal joins straight to the related table, so the related
                # type's row scoping has to be re-applied or it is bypassed.
                scope_q = _tortoise_relation_scope_q(backend, model, rel_name, info)
                # Matched on the parent's key: across a to-many relation the join
                # repeats rows, and into a scoped type a parent with no related
                # row has to answer as one whose related row is hidden does.
                by_key = kind in _TO_MANY_REL_TYPES or scope_q is not None
                is_null_val = getattr(nested_filter, "is_null", strawberry.UNSET)
                if (
                    is_null_val is not strawberry.UNSET
                    and is_null_val is not None
                    and backend is not None
                    and (by_key or kind == "BackwardOneToOneRelation")
                ):
                    # "Has no related row" has to mean "none the caller can see".
                    present = _tortoise_has_related(
                        backend, model, rel_name, info, _prefix
                    )
                    return (~present if is_null_val else present), query
                if _apart and is_null_val not in (strawberry.UNSET, None):
                    return Q(**{f"{rel_name}_id__isnull": is_null_val}), query
                aggregate = relation_aggregate(nested_filter)
                count = relation_count(nested_filter)
                apart = _apart or needs_row_of_its_own(nested_filter)
                if apart:
                    rel_model = backend._relation_target_model(model, rel_name)
                    rel_row = row.hop(type(nested_filter), rel_model)
                    inner_kw = {
                        **recurse_kw,
                        "query": query,
                        "model": rel_model,
                        "_prefix": "",
                        "_row": rel_row,
                        "_apart": True,
                    }
                if aggregate is not None:
                    if kind not in _TO_MANY_REL_TYPES:
                        refuse_to_one_aggregate(rel_name)
                    bounds = aggregate_bounds(aggregate)
                    if any(bound.function == "median" for bound in bounds):
                        refuse_median(_tortoise_dialect(model))
                    with past_a_hop():
                        where, query = _build_tortoise_filter(
                            aggregate.where, **{**inner_kw, "_depth": _depth + 2}
                        )
                    return _tortoise_aggregate_q(
                        backend, rel_row, rel_name, info, where, bounds
                    ), query
                if count is not None and apart and kind in _TO_MANY_REL_TYPES:
                    limits = count_bounds(count)
                    with past_a_hop():
                        where, query = _build_tortoise_filter(
                            count.where, **{**inner_kw, "_depth": _depth + 2}
                        )
                    return _tortoise_correlated_count_q(
                        backend, rel_row, rel_name, info, where, limits
                    ), query
                if count is not None:
                    if kind not in _TO_MANY_REL_TYPES:
                        refuse_to_one_count(rel_name)
                    bounds = count_bounds(count)
                    with past_a_hop():
                        where, query = _build_tortoise_filter(
                            count.where,
                            query=query,
                            model=backend._relation_target_model(model, rel_name),
                            info=info,
                            backend=backend,
                            max_depth=max_depth,
                            max_branches=max_branches,
                            enable_regex=enable_regex,
                            max_in_list_size=max_in_list_size,
                            _depth=_depth + 2,
                            _on_query=False,
                        )
                    return _tortoise_count_q(
                        backend, model, rel_name, info, where, bounds, _prefix
                    ), query
                hop_prefix = "" if by_key else _prefix
                reference = _tortoise_reference_key(model, rel_name)
                if reference is not None:
                    fk_col, key_name = reference
                    fk_clause = build_reference_object_filter_clause(
                        nested_filter,
                        key=key_name,
                        build_field_clause=_build_tortoise_reference_field_clause,
                        custom_filter_keys=custom_filter_keys,
                        max_branches=max_branches,
                        max_depth=max_depth,
                        depth=_depth + 1,
                        key_is_set=Q(**{f"{hop_prefix}{fk_col}__isnull": False}),
                        fk_prefix=f"{hop_prefix}{fk_col}",
                        enable_regex=enable_regex,
                        max_in_list_size=max_in_list_size,
                    )
                    if fk_clause is not None:
                        if scope_q is None:
                            return fk_clause, query
                        return _tortoise_matching_rows(
                            model, scope_q & fk_clause, _prefix
                        ), query
                if apart:
                    with past_a_hop():
                        where, query = _build_tortoise_filter(nested_filter, **inner_kw)
                    if where is None:
                        return None, query
                    return _tortoise_exists_q(
                        backend, rel_row, rel_name, info, where
                    ), query
                with past_a_hop():
                    nested_clause, query = _build_tortoise_filter(
                        nested_filter,
                        query=query,
                        model=(
                            backend._relation_target_model(model, rel_name)
                            if backend is not None and model is not None
                            else None
                        ),
                        info=info,
                        backend=backend,
                        max_depth=max_depth,
                        max_branches=max_branches,
                        enable_regex=enable_regex,
                        max_in_list_size=max_in_list_size,
                        _depth=_depth + 1,
                        _prefix=f"{hop_prefix}{rel_name}__",
                        _on_query=False,
                    )
                if (
                    nested_clause is not None
                    and backend is not None
                    and model is not None
                    and is_null_val in (strawberry.UNSET, None)
                ):
                    # Joined, a row with no related row reads NULL throughout,
                    # which a ``not`` further out would leave as NULL.
                    related = backend._relation_target_model(model, rel_name)
                    present = f"{hop_prefix}{rel_name}__{related._meta.pk_attr}"
                    nested_clause = Q(**{f"{present}__isnull": False}) & nested_clause
                if nested_clause is None or not by_key:
                    return nested_clause, query
                if scope_q is not None:
                    nested_clause = scope_q & nested_clause
                return _tortoise_matching_rows(model, nested_clause, _prefix), query
        elif key == "all":
            if len(val) > max_branches:
                raise ValueError(
                    f"Filter has {len(val)} branches; maximum is {max_branches}"
                )
            clauses = []
            for f in val:
                sub_clause, query = _build_tortoise_filter(
                    f, **{**recurse_kw, "query": query, "_on_query": _on_query}
                )
                if sub_clause is not None:
                    clauses.append(sub_clause)
            if not clauses:
                return None, query
            result = clauses[0]
            for s in clauses[1:]:
                result = result & s
            return result, query
        elif key == "any":
            if len(val) > max_branches:
                raise ValueError(
                    f"Filter has {len(val)} branches; maximum is {max_branches}"
                )
            clauses = []
            for f in val:
                sub_clause, query = _build_tortoise_filter(
                    f, **{**recurse_kw, "query": query}
                )
                if sub_clause is not None:
                    clauses.append(sub_clause)
            if not clauses:
                return None, query
            result = clauses[0]
            for s in clauses[1:]:
                result = result | s
            return result, query
        elif key == "not_":
            inner, query = _build_tortoise_filter(val, **{**recurse_kw, "query": query})
            return (_NotQ(inner) if inner is not None else None), query
        elif key == "one_of":
            if len(val) > max_branches:
                raise ValueError(
                    f"Filter has {len(val)} branches; maximum is {max_branches}"
                )
            clauses = []
            for f in val:
                sub_clause, query = _build_tortoise_filter(
                    f, **{**recurse_kw, "query": query}
                )
                if sub_clause is not None:
                    clauses.append(sub_clause)
            if not clauses:
                return None, query
            result = clauses[0]
            for s in clauses[1:]:
                result = result | s
            return result, query
        elif key in custom_filters:
            if not _on_query:
                clause = _tortoise_custom_filter_q(
                    custom_filters[key], filter_input, model, val, info, _prefix
                )
                return clause, query
            query = invoke_custom_callback(
                custom_filters[key],
                filter_input,
                query=query,
                value=val,
                info=info,
            )
            return None, query
        else:
            raise unknown_filter_key(filter_input, key)

    return None, query


def _tortoise_reference_key(
    model: type | None, rel_name: str
) -> tuple[str, str] | None:
    """The parent's foreign key column and the related key it holds.

    Only a forward foreign key to the related primary key: the key is then on
    the parent's own row, and comparing it needs no join. A reverse or
    many-to-many relation has no such column.
    """
    if model is None:
        return None
    field = model._meta.fields_map.get(rel_name)  # type: ignore[attr-defined]
    if (
        _relation_kind(field) not in _FORWARD_REL_TYPES
        or not field.to_field_instance.pk
    ):
        return None
    return field.source_field, field.to_field_instance.model_field_name


def _tortoise_custom_filter_q(
    handler: Any, filter_input: Any, model: Any, value: Any, info: Any, prefix: str
) -> Any:
    """A ``@filter_field`` as a condition on rows of *model*.

    The handler narrows a query of its own over *model*, and the rows it
    keeps are matched by key, so the condition can be negated, made one
    alternative of several, or tested on a related row.
    """
    from tortoise.expressions import Q, Subquery

    narrowed = invoke_custom_callback(
        handler, filter_input, query=model.all(), value=value, info=info
    )
    pk_attr = model._meta.pk_attr
    keys = _keyed_rows(narrowed).values(pk_attr)
    return Q(**{f"{prefix}{pk_attr}__in": Subquery(keys)})


def _tortoise_checked_q(model: Any, q: Any) -> Any:
    """*q*, once it is known to resolve on *model*.

    Tortoise rejects an unknown filter name only when the query runs, in a
    message listing every column of the model. Checked here, the client gets
    the short message the other backends give. A value its column cannot
    convert, such as a string for a duration, fails here too, with a Python
    error of the conversion's own, and one a field's validator refuses with a
    message naming the validator.
    """
    from tortoise.exceptions import BaseORMException, FieldError
    from tortoise.expressions import ResolveContext

    try:
        q.resolve(
            ResolveContext(
                model=model,
                table=model._meta.basetable,
                annotations={},
                custom_filters={},
            )
        )
    except FieldError:
        raise ValueError(_READ_REFUSED) from None
    except (BaseORMException, TypeError, AttributeError, ValueError) as exc:
        raise ValueError(_READ_REFUSED) from exc
    return q


def _build_tortoise_reference_lookup(
    col_name: str,
    lookup: Any,
    *,
    max_in_list_size: int = 500,
) -> Any:
    from tortoise.queryset import Q

    if not is_reference_lookup(lookup):
        raise TypeError("Expected ReferenceLookup for FK / reference filtering.")

    q = Q()
    fields = lookup.__class__.__dataclass_fields__

    for op_name in fields:
        val = getattr(lookup, op_name)
        if val is strawberry.UNSET or val is None:
            continue

        if op_name == "is_null":
            q = q & Q(**{f"{col_name}__isnull": val})
        elif op_name in ("in_list", "not_in_list"):
            if len(val) > max_in_list_size:
                raise ValueError(
                    f"in_list/not_in_list has {len(val)} items; "
                    f"maximum is {max_in_list_size}"
                )
            if op_name == "in_list":
                q = q & Q(**{f"{col_name}__in": val})
            else:
                q = q & ~Q(**{f"{col_name}__in": val})
        elif op_name == "neq":
            q = q & ~Q(**{f"{col_name}": val})
        elif op_name == "exact":
            q = q & Q(**{f"{col_name}": val})

    return q


def _build_tortoise_reference_field_clause(
    field_input: Any,
    *,
    fk_prefix: str,
    enable_regex: bool = False,
    max_in_list_size: int = 500,
) -> Any:
    from tortoise.queryset import Q

    q = Q()
    fields = field_input.__class__.__dataclass_fields__

    for col_name in fields:
        lookup = getattr(field_input, col_name)
        if lookup is strawberry.UNSET or lookup is None:
            continue
        if is_reference_lookup(lookup):
            q = q & _build_tortoise_reference_lookup(
                fk_prefix,
                lookup,
                max_in_list_size=max_in_list_size,
            )
        elif is_fk_shortcut_lookup(lookup):
            q = q & _build_tortoise_lookup(
                fk_prefix,
                lookup,
                enable_regex=enable_regex,
                max_in_list_size=max_in_list_size,
            )
        else:
            raise TypeError(
                f"Expected ReferenceLookup or FK-mappable IntComparisonLookup "
                f"for reference field '{col_name}'."
            )

    return q


def _build_tortoise_field_clause(
    field_input: Any,
    *,
    prefix: str = "",
    enable_regex: bool = False,
    max_in_list_size: int = 500,
) -> Any:
    """Translate a *Field input into column-level Tortoise Q conditions."""
    from tortoise.queryset import Q

    q = Q()
    fields = field_input.__class__.__dataclass_fields__

    for col_name in fields:
        lookup = getattr(field_input, col_name)
        if lookup is strawberry.UNSET or lookup is None:
            continue
        col_q = _build_tortoise_lookup(
            f"{prefix}{col_name}",
            lookup,
            enable_regex=enable_regex,
            max_in_list_size=max_in_list_size,
        )
        q = q & col_q

    return q


def _build_tortoise_lookup(
    col_name: str,
    lookup: Any,
    *,
    enable_regex: bool = False,
    max_in_list_size: int = 500,
) -> Any:
    """Translate a single lookup object into Tortoise Q conditions."""
    if is_reference_lookup(lookup):
        return _build_tortoise_reference_lookup(
            col_name,
            lookup,
            max_in_list_size=max_in_list_size,
        )

    from tortoise.queryset import Q

    q = Q()
    fields = lookup.__class__.__dataclass_fields__

    for op_name in fields:
        val = getattr(lookup, op_name)
        if val is strawberry.UNSET or val is None:
            continue

        if op_name == "is_null":
            q = q & Q(**{f"{col_name}__isnull": val})
        elif op_name in ("in_list", "not_in_list"):
            if len(val) > max_in_list_size:
                raise ValueError(
                    f"in_list/not_in_list has {len(val)} items; "
                    f"maximum is {max_in_list_size}"
                )
            if op_name == "in_list":
                q = q & Q(**{f"{col_name}__in": val})
            else:
                q = q & ~Q(**{f"{col_name}__in": val})
        elif op_name == "range":
            q = q & Q(**{f"{col_name}__range": (val.start, val.end)})
        elif op_name == "neq":
            q = q & ~Q(**{f"{col_name}": val})
        elif op_name in ("regex", "i_regex"):
            raise ValueError(f"Regex filters are disabled: {_NO_REGEX}")
        elif op_name in _LOOKUP_TO_TORTOISE:
            suffix = _LOOKUP_TO_TORTOISE[op_name]
            q = q & Q(**{f"{col_name}{suffix}": val})

    return q


# ---------------------------------------------------------------------------
# Ordering translation
# ---------------------------------------------------------------------------


def _apply_python_ordering(
    items: list[Any],
    orderings: list[tuple[str, bool, bool | None, bool | None]] | None,
) -> list[Any]:
    if not orderings:
        return items

    ordered = list(items)
    for col_name, descending, nulls_first, nulls_last in reversed(orderings):
        null_items = [item for item in ordered if getattr(item, col_name, None) is None]
        value_items = [
            item for item in ordered if getattr(item, col_name, None) is not None
        ]
        value_items.sort(key=lambda item: getattr(item, col_name), reverse=descending)

        if nulls_first:
            ordered = null_items + value_items
        elif nulls_last or descending:
            ordered = value_items + null_items
        else:
            ordered = null_items + value_items

    return ordered


def _build_tortoise_ordering(
    order_input: Any,
    _prefix: str = "",
    *,
    query: Any = None,
    info: Any = None,
    model: type | None = None,
    backend: Any = None,
) -> tuple[list[tuple[str, bool, bool | None, bool | None]], Any]:
    """Return ``(ordering_tuples, query)``."""
    clauses: list[tuple[str, bool, bool | None, bool | None]] = []
    fields = order_input.__class__.__dataclass_fields__
    custom_orders = getattr(type(order_input), "_custom_orders", {})

    for key in fields:
        val = getattr(order_input, key)
        if val is strawberry.UNSET or val is None:
            continue

        if key == "field":
            clauses.extend(_build_tortoise_order_field(val, _prefix))
        elif key == "object":
            obj_fields = val.__class__.__dataclass_fields__
            for rel_name in obj_fields:
                nested = getattr(val, rel_name)
                if nested is strawberry.UNSET or nested is None:
                    continue
                if backend is not None and model is not None:
                    backend.reject_scoped_order_traversal(
                        model, rel_name, type(order_input)
                    )
                sub_clauses, query = _build_tortoise_ordering(
                    nested,
                    _prefix=f"{_prefix}{rel_name}__",
                    query=query,
                    info=info,
                    model=(
                        backend._relation_target_model(model, rel_name)
                        if backend is not None and model is not None
                        else None
                    ),
                    backend=backend,
                )
                clauses.extend(sub_clauses)
        elif key in custom_orders:
            query = invoke_custom_callback(
                custom_orders[key],
                order_input,
                query=query,
                value=val,
                info=info,
            )

    return clauses, query


def _build_tortoise_order_field(
    field_input: Any, prefix: str = ""
) -> list[tuple[str, bool, bool | None, bool | None]]:
    clauses: list[tuple[str, bool, bool | None, bool | None]] = []
    fields = field_input.__class__.__dataclass_fields__

    for col_name in fields:
        direction = getattr(field_input, col_name)
        if direction is strawberry.UNSET or direction is None:
            continue
        dir_value = direction.value if hasattr(direction, "value") else str(direction)
        clauses.append(
            (
                f"{prefix}{col_name}",
                dir_value.startswith("DESC"),
                "NULLS_FIRST" in dir_value,
                "NULLS_LAST" in dir_value,
            )
        )

    return clauses


# ---------------------------------------------------------------------------
# Grouping helpers
# ---------------------------------------------------------------------------


def _pypika(queryset: Any) -> Any:
    """The pypika query *queryset* runs, to be nested in a larger one.

    Nested, it keeps its values as parameters, numbered with the rest of the
    statement's when that is rendered.
    """
    queryset._choose_db_if_not_chosen()
    queryset._make_query()
    return queryset.query


class _Median(AggregateFunction):  # type: ignore[misc]
    """The median of a column, as PostgreSQL works it out."""

    def __init__(self, term: Any) -> None:
        super().__init__("PERCENTILE_CONT", term)

    def get_function_sql(self, ctx: Any) -> str:
        column = self.get_arg_sql(self.args[0], ctx)
        return f"PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY {column})"


class _GroupedRows:
    """*query*'s rows, once per key, joined to what every group-by path reads.

    Built as one pypika statement over the model's table: Tortoise cannot
    join a scoped subquery, nor number rows in a window. Each hop is an outer
    join to the related type's scoped rows, so a hidden related row reads as
    ``None``, as it does on the type. Across a to-many hop the join is to the
    visible rows alone, leaving one ``None`` row for a parent with none.
    """

    def __init__(
        self, backend: Any, query: Any, model: type, paths: list[Any], info: Any
    ) -> None:
        from pypika_tortoise import Table

        query._choose_db_if_not_chosen()
        self.db = query._db
        self.query_class = self.db.query_class
        self.backend = backend
        self.model = model
        self.info = info
        meta = model._meta  # type: ignore[attr-defined]
        self.base = Table(meta.db_table)
        self.pk = self.base.field(meta.db_pk_column)
        query = _keyed_rows(query)
        self.query = query
        own = _pypika(query.values_list(meta.pk_attr, flat=True))
        self.stmt = self.query_class.from_(self.base).where(self.pk.isin(own))
        self._joined: dict[tuple[str, ...], Any] = {}
        self.values: dict[str, Any] = {}
        self._readers: dict[str, Any] = {}
        for path in paths:
            self._add(path)
        if any(hop.many for path in paths for hop in path.hops):
            # A row joined to two related rows with the same values would be
            # grouped twice under one key, so its keys are taken once each.
            pairs = (
                self.stmt.select(self.pk.as_("_orm_pk"), *self.selected())
                .distinct()
                .as_("_orm_pairs")
            )
            self.stmt = (
                self.query_class.from_(self.base)
                .join(pairs)
                .on(pairs.field("_orm_pk") == self.pk)
            )
            self.values = {alias: pairs.field(alias) for alias in self.values}

    def selected(self) -> list[Any]:
        return [term.as_(alias) for alias, term in self.values.items()]

    def read(self, row: dict[str, Any]) -> dict[str, Any]:
        """Each path's value in *row*, as the field reads it."""
        return {alias: read(row[alias]) for alias, read in self._readers.items()}

    async def execute(self, stmt: Any) -> list[dict[str, Any]]:
        sql, values = stmt.get_parameterized_sql()
        return await self.db.execute_query_dict(sql, values)

    def aggregates(self, requested: dict[str, Any]) -> dict[str, tuple[Any, Any]]:
        """The requested aggregates over the model's columns, with their readers."""
        from pypika_tortoise import functions

        meta = self.model._meta  # type: ignore[attr-defined]
        found: dict[str, tuple[Any, Any]] = {}
        if requested.get("count"):
            found["_count"] = (functions.Count("*"), _same)
        for name, aggregate in (
            ("sum", functions.Sum),
            ("avg", functions.Avg),
            ("median", self._median),
            ("min", functions.Min),
            ("max", functions.Max),
        ):
            for field_name in requested.get(name, []):
                column = self.base.field(meta.fields_db_projection[field_name])
                # A raw row holds what the driver hands back, which for a
                # date or a boolean on SQLite is not what the field reads as.
                read = (
                    _same
                    if name in ("avg", "median")
                    else meta.fields_map[field_name].to_python_value
                )
                found[f"_{name}_{field_name}"] = (aggregate(column), read)
        return found

    def _median(self, column: Any) -> Any:
        dialect = self.db.capabilities.dialect
        refuse_median(dialect)
        return _Median(column)

    def rankable(self, term: Any, field: Any) -> Any:
        """*term* as a value the database has a ``MIN`` and ``MAX`` of, or ``None``.

        PostgreSQL has neither for a UUID nor a boolean. A UUID's text sorts as
        the UUID does, and a boolean's integer as the boolean does, false first.
        A term with no *field*, the set an ``objects:`` reads, is text.
        """
        from pypika_tortoise import functions

        if field is None:
            return term
        kinds = {cls.__name__ for cls in type(field).__mro__}
        if kinds & _UNRANKABLE_FIELDS:
            return None
        if self.db.capabilities.dialect != "postgres":
            return term
        if "UUIDField" in kinds:
            return functions.Cast(term, "VARCHAR")
        if "BooleanField" in kinds:
            return functions.Cast(term, "INTEGER")
        return term

    def ordering(
        self, query: Any, order_input: Any
    ) -> list[tuple[Any, Any, bool, Any]]:
        """``(term, field, descending, nulls)`` for the order the connection reads in.

        The client's ``order`` when given, else the query's own. An order
        through a to-many relation is left out: its join would repeat rows.
        The set an ``objects:`` reads is one value per row, and stays.
        """
        from strawberry_orm.grouping import SetOrder, order_terms

        meta = self.model._meta  # type: ignore[attr-defined]
        found: list[tuple[Any, Any, bool, Any]] = []
        if order_input:
            for term in order_terms(self.backend, self.model, order_input):
                if isinstance(term, SetOrder):
                    found.append(
                        (self._together(term.path), None, term.descending, None)
                    )
                else:
                    self._order_entry(term, self.model, self.base, (), found)
            return found
        from pypika_tortoise import Order

        orderings = list(query._orderings)
        # Tortoise falls back to the model's ordering, but not for annotated queries.
        if not orderings and not query._annotations:
            orderings = list(meta.ordering)
        for name, order in orderings:
            column = meta.fields_db_projection.get(name)
            if column is not None:
                found.append(
                    (
                        self.base.field(column),
                        meta.fields_map[name],
                        order == Order.desc,
                        None,
                    )
                )
        return found

    def _order_entry(
        self,
        entry: Any,
        model: type,
        table: Any,
        chain: tuple[str, ...],
        found: list[tuple[Any, Any, bool, Any]],
    ) -> None:
        from pypika_tortoise import JoinType, Table

        meta = model._meta  # type: ignore[attr-defined]
        for key in entry.__class__.__dataclass_fields__:
            value = getattr(entry, key)
            if value is strawberry.UNSET or value is None:
                continue
            if key == "field":
                for name, descending, first, last in _build_tortoise_order_field(value):
                    nulls = "first" if first else "last" if last else None
                    column = table.field(meta.fields_db_projection[name])
                    found.append((column, meta.fields_map[name], descending, nulls))
            elif key == "object":
                for relation in value.__class__.__dataclass_fields__:
                    nested = getattr(value, relation)
                    if nested is strawberry.UNSET or nested is None:
                        continue
                    self.backend.reject_scoped_order_traversal(
                        model, relation, type(entry)
                    )
                    field = meta.fields_map[relation]
                    if _relation_kind(field) not in _FORWARD_REL_TYPES:
                        continue
                    target = field.related_model
                    hop = (*chain, relation)
                    joined = self._joined.get(("_orm_order", *hop))
                    if joined is None:
                        joined = Table(target._meta.db_table).as_(
                            f"_orm_o{len(self._joined)}"
                        )
                        to_name = field.to_field_instance.model_field_name
                        self.stmt = self.stmt.join(joined, how=JoinType.left).on(
                            joined.field(target._meta.fields_db_projection[to_name])
                            == table.field(
                                meta.fields_db_projection[field.source_field]
                            )
                        )
                        self._joined[("_orm_order", *hop)] = joined
                    self._order_entry(nested, target, joined, hop, found)

    def _add(self, path: Any) -> None:
        entity, owner, chain = self.base, self.model, ()
        for hop in path.hops:
            chain = (*chain, hop.relation)
            if chain not in self._joined:
                self._joined[chain] = self._join(entity, hop)
            entity, owner = self._joined[chain], hop.target
        if path.through is not None:
            limit = self.backend._max_group_key_rows + 1
            term, read = self._together(path, limit=limit), _same
        elif path.custom is not None:
            term, read = self._custom(path), _same
        else:
            field = owner._meta.fields_map[path.column]
            term = entity.field(owner._meta.fields_db_projection[path.column])
            read = field.to_python_value
            if path.interval is not None:
                dialect = self.db.capabilities.dialect
                term = _truncate(term, field, path.interval, dialect)
                read = _same
        self.values[path.alias] = term
        self._readers[path.alias] = read

    def _join(self, entity: Any, hop: Any) -> Any:
        """Outer-join the rows of *hop*'s target the caller may see."""
        from pypika_tortoise import JoinType, Table

        alias = f"_orm_r{len(self._joined)}"
        restrict = self.backend.relation_scope(hop.model, hop.relation, self.info)
        rows = hop.target.all()
        if restrict is not None:
            rows = restrict(rows, self.info)
        field = hop.model._meta.fields_map[hop.relation]
        parent, target = hop.model._meta, hop.target._meta
        kind = _relation_kind(field)
        if kind == "ManyToManyFieldInstance":
            # The through table goes inside the scoped rows: joined outside, a
            # link to a hidden row would still add a row of its own.
            through = Table(field.through)
            visible = _pypika(rows).as_(f"{alias}_rows")
            joined = (
                self.query_class.from_(through)
                .join(visible)
                .on(
                    through.field(field.forward_key)
                    == visible.field(target.db_pk_column)
                )
                .select(
                    visible.star, through.field(field.backward_key).as_("_orm_parent")
                )
                .as_(alias)
            )
            on = joined.field("_orm_parent") == entity.field(parent.db_pk_column)
        elif kind in _FORWARD_REL_TYPES:
            joined = _pypika(rows).as_(alias)
            to_name = field.to_field_instance.model_field_name
            on = joined.field(target.fields_db_projection[to_name]) == entity.field(
                parent.fields_db_projection[field.source_field]
            )
        else:
            joined = _pypika(rows).as_(alias)
            to_name = field.to_field_instance.model_field_name
            on = joined.field(
                target.fields_db_projection[field.relation_field]
            ) == entity.field(parent.fields_db_projection[to_name])
        self.stmt = self.stmt.join(joined, how=JoinType.left).on(on)
        return joined

    def _together(self, path: Any, *, limit: int | None = None) -> Any:
        return _together(self.backend, self.db, self.base, path, self.info, limit=limit)

    def _custom(self, path: Any) -> Any:
        """The term a ``@group_field`` method groups by.

        The method may return a Tortoise expression (``F``, a function, a
        ``Case``), a field name, or a pypika term.
        """
        from pypika_tortoise import JoinType
        from tortoise.expressions import Expression, F, ResolveContext

        expr = invoke_custom_callback(
            path.custom,
            path.owner,
            query=self.query,
            value=path.value,
            info=self.info,
        )
        if isinstance(expr, tuple):
            expr = expr[0]
        if isinstance(expr, str):
            expr = F(expr)
        if not isinstance(expr, Expression):
            return expr
        resolved = expr.resolve(
            ResolveContext(
                model=self.model, table=self.base, annotations={}, custom_filters={}
            )
        )
        for table, criterion in resolved.joins:
            self.stmt = self.stmt.join(table, how=JoinType.left).on(criterion)
        return resolved.term


def _together(
    backend: Any,
    db: Any,
    base: Any,
    path: Any,
    info: Any,
    *,
    limit: int | None = None,
) -> Any:
    """The related rows *path* reads of each row of *base*, as JSON text.

    The rows the caller may see, their columns in an array each, distinct
    and sorted so a set of rows reads as the same text wherever it is
    read; ``[]`` for none. PostgreSQL sorts again inside the aggregate,
    which alone it promises to keep; SQLite keeps an ordered subquery's.
    At most *limit* of them are read: a group key is refused past
    ``max_group_key_rows`` rows, and reading one more tells it so.
    """
    from pypika_tortoise import Table
    from pypika_tortoise.functions import Cast, Coalesce, Function
    from pypika_tortoise.terms import Bracket, Field, LiteralValue

    hop = path.through
    alias = f"_orm_t{path.alias}"
    restrict = backend.relation_scope(hop.model, hop.relation, info)
    rows = hop.target.all()
    if restrict is not None:
        rows = restrict(rows, info)
    visible = _pypika(rows).as_(f"{alias}_rows")
    field = hop.model._meta.fields_map[hop.relation]
    parent, target = hop.model._meta, hop.target._meta
    names = [f"_orm_c{index}" for index in range(len(path.columns))]
    dialect = db.capabilities.dialect
    columns = []
    for column, interval, name in zip(path.columns, path.intervals, names, strict=True):
        term = visible.field(target.fields_db_projection[column])
        if interval is not None:
            term = _truncate(term, target.fields_map[column], interval, dialect)
        columns.append(term.as_(name))
    if _relation_kind(field) == "ManyToManyFieldInstance":
        through = Table(field.through).as_(f"{alias}_link")
        linked = (
            db.query_class.from_(visible)
            .join(through)
            .on(through.field(field.forward_key) == visible.field(target.db_pk_column))
            .where(through.field(field.backward_key) == base.field(parent.db_pk_column))
        )
    else:
        to_name = field.to_field_instance.model_field_name
        linked = db.query_class.from_(visible).where(
            visible.field(target.fields_db_projection[field.relation_field])
            == base.field(parent.fields_db_projection[to_name])
        )
    found = linked.select(*columns).distinct()
    for name in names:
        found = found.orderby(Field(name))
    if limit is not None:
        found = found.limit(limit)
    found = found.as_(alias)
    values = [found.field(name) for name in names]
    if dialect == "sqlite":
        together = Function("JSON_GROUP_ARRAY", Function("JSON_ARRAY", *values))
    elif dialect == "postgres":
        in_order = ", ".join(f'"{alias}"."{name}"' for name in names)
        together = Cast(
            LiteralValue(f"JSON_AGG(JSON_BUILD_ARRAY({in_order}) ORDER BY {in_order})"),
            "TEXT",
        )
    else:
        raise ValueError(
            f"Grouping or ordering by objects: is supported on PostgreSQL and "
            f"SQLite, not {dialect}."
        )
    # Bracketed: pypika drops a subquery's own brackets in GROUP BY.
    return Coalesce(
        Bracket(db.query_class.from_(found).select(together)),
        LiteralValue("'[]'"),
    )


def _same(value: Any) -> Any:
    return value


def _in_utc(value: Any) -> Any:
    """*value* moved to UTC, if it is a datetime that knows its offset."""
    if isinstance(value, datetime.datetime) and value.tzinfo is not None:
        return value.astimezone(datetime.UTC)
    return value


def _nulls_rank(term: Any, nulls: str) -> Any:
    """A term sorting *term*'s nulls before (``"first"``) or after the rest."""
    from pypika_tortoise import Case

    first = nulls == "first"
    return Case().when(term.isnull(), 0 if first else 1).else_(1 if first else 0)


class _NullsRank(ExpressionFunction):  # type: ignore[misc]
    """``_nulls_rank`` of a field, by name, to annotate a queryset with."""

    def __init__(self, field: str, nulls: str) -> None:
        super().__init__(field)
        self.nulls = nulls

    def _get_function_field(self, field: Any, *default_values: Any) -> Any:
        return _nulls_rank(field, self.nulls)


def _order_by(stmt: Any, term: Any, descending: bool, nulls: str | None) -> Any:
    from pypika_tortoise import Order

    if nulls is not None:
        stmt = stmt.orderby(_nulls_rank(term, nulls))
    return stmt.orderby(term, order=Order.desc if descending else Order.asc)


def _truncate(term: Any, field: Any, interval: Any, dialect: str) -> Any:
    """*term* cut down to the start of its *interval*.

    PostgreSQL cuts a ``timestamptz`` in the session's time zone. SQLite keeps
    datetimes as text, so the start of the period is rendered as ISO text.
    The constants are written into the statement rather than bound: a bound
    value would make the grouped expression differ from the selected one.
    """
    from pypika_tortoise.functions import Cast, Function
    from pypika_tortoise.terms import LiteralValue

    from strawberry_orm.grouping import SQLITE_PERIOD_START
    from strawberry_orm.types import DateGroupByInterval

    is_datetime = type(field).__name__ == "DatetimeField"
    if dialect == "postgres":
        kind = LiteralValue(f"'{interval.value.lower()}'")
        truncated = Function("DATE_TRUNC", kind, term)
        return truncated if is_datetime else Cast(truncated, "DATE")
    if dialect == "sqlite":
        fmt = "'%Y-%m-%dT%H:%M:%S'" if is_datetime else "'%Y-%m-%d'"
        if interval is DateGroupByInterval.QUARTER:
            month = (
                Cast(Function("STRFTIME", LiteralValue("'%m'"), term), "INTEGER") - 1
            )
            months_in = month - month / 3 * 3
            modifiers: list[Any] = [
                LiteralValue("'start of month'"),
                Function("PRINTF", LiteralValue("'-%d months'"), months_in),
            ]
        else:
            modifiers = [
                LiteralValue(f"'{modifier}'")
                for modifier in SQLITE_PERIOD_START[interval]
            ]
        return Function("STRFTIME", LiteralValue(fmt), term, *modifiers)
    raise ValueError(
        f"Grouping by a date interval is supported on PostgreSQL and SQLite, "
        f"not {dialect}."
    )


def _ordered_to_the_row(query: Any) -> Any:
    """*query* in an order no two rows share: its own, then the primary key.

    Each page is cut by its own query, and a database breaks ties in a
    non-unique order however it likes, differently from one page to the next,
    so a row could land on two pages and another on none.
    """
    from pypika_tortoise import Order

    meta = query.model._meta
    orderings = list(query._orderings)
    # Tortoise falls back to the model's ordering, but not for annotated queries.
    if not orderings and not query._annotations:
        orderings = list(meta.ordering)
    if any(field == meta.pk_attr for field, _ in orderings):
        return query
    ordered = query._clone()
    ordered._orderings = [*orderings, (meta.pk_attr, Order.asc)]
    return ordered


def _write_connection(model: type) -> str:
    """The name of the connection Tortoise writes *model*'s rows on.

    A router's ``db_for_write`` can send them past the model's own connection.
    """
    from tortoise.router import router

    return (router.db_for_write(model) or model._meta.db).connection_name  # type: ignore[attr-defined]


class _ReadsWhereWritesGo:
    """A router sending each read a write makes where the write goes.

    First among Tortoise's routers: one of the app's may send reads to a
    replica, which a write must not decide on.
    """

    def db_for_read(self, model: type) -> str | None:
        return _write_connection(model) if is_writing() else None


_READS_WHERE_WRITES_GO = _ReadsWhereWritesGo()


@contextmanager
def _reads_where_writes_go() -> Any:
    """Run a write, its reads sent where it writes.

    ``Tortoise.init()`` sets the app's routers afresh, so the router sending
    them is put first on every write.
    """
    from tortoise.router import router

    routers = router._routers
    if routers and routers[0] is not _READS_WHERE_WRITES_GO:
        routers.insert(0, _READS_WHERE_WRITES_GO)
    with writing():
        yield


@contextmanager
def _read_errors() -> Any:
    """Raise what a client may see in place of an error running a read.

    The database's message names tables and columns, Tortoise's own for a
    field it cannot resolve lists every column of the model, one for a value a
    validator refused names the validator, and one for a missing row names the
    model's class, so the original is kept only as the cause, for the server
    log.
    """
    with _orm_errors(_READ_REFUSED):
        yield


@contextmanager
def _write_errors() -> Any:
    """Raise what a client may see in place of the database refusing a write.

    The driver's error names the table and column, and on PostgreSQL the
    row's values, and Tortoise's ``ValidationError`` names the field and the
    value it refused, so each is kept only as the cause, for the server log.
    """
    with _orm_errors(WRITE_REFUSED):
        yield


#: Where Tortoise builds and runs a statement.
_STATEMENT_MODULES = ("tortoise.backends.", "tortoise.queryset")


@contextmanager
def _orm_errors(refused: str) -> Any:
    """Raise *refused* in place of any error Tortoise or its driver raises.

    Tortoise's database client passes most of its driver's errors on as they
    are, and the driver raises ``OverflowError`` for an integer its column
    type cannot hold, ``UnicodeEncodeError`` for a lone surrogate, and a
    field preparing a value whatever it likes.
    """
    from tortoise.exceptions import BaseORMException, DBConnectionError

    try:
        yield
    except DBConnectionError as exc:
        raise ConnectionError("Database connection failed") from exc
    except (BaseORMException, OverflowError, *driver_errors()) as exc:
        raise ValueError(refused) from exc
    except Exception as exc:
        if not raised_by_orm(exc, ("tortoise.",), _STATEMENT_MODULES):
            raise
        raise ValueError(refused) from exc
