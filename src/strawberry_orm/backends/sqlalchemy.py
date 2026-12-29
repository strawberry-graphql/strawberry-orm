"""SQLAlchemy backend -- built from scratch using SQLAlchemy introspection."""

from __future__ import annotations

import dataclasses
import datetime
import functools
import sys
import uuid
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from decimal import Decimal
from functools import partial
from typing import Any

import strawberry
from sqlalchemy import Column, String
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm.state import InstanceState
from sqlalchemy.sql import Select
from sqlalchemy.sql.functions import FunctionElement
from strawberry.extensions import SchemaExtension

from strawberry_orm._async import Steps, run_orm_work
from strawberry_orm._async import drive as _drive
from strawberry_orm._quoting import quoted
from strawberry_orm.backends._base import (
    _AGGREGATES,
    SCOPE_LIMIT_REFUSED,
    WRITE_REFUSED,
    AggregateMeta,
    BaseBackend,
    driver_errors,
    extract_element_type,
    invoke_custom_callback,
    key_in_range,
    model_is_type_of,
    past_a_hop,
    raised_by_orm,
    requested_aggregates,
    signed_value,
    unknown_filter_key,
)
from strawberry_orm.backends.filter_aggregate import (
    AGGREGATE_MISPLACED,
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
    FilterRow,
    is_compare_arm,
    read_comparison,
    reads_outer_rows,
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
    MAX_REGEX_TEXT_LENGTH,
    check_regex,
    is_fk_shortcut_lookup,
    is_reference_lookup,
)
from strawberry_orm.lazy_resolution import reads_relation
from strawberry_orm.optimizer import OptimizerExtension
from strawberry_orm.optimizer.planning import Planner, Relation, cast_type_name
from strawberry_orm.types import DateGroupByInterval
from strawberry_orm.upserts import writing

#: Relation-name sets by model class; see :meth:`SQLAlchemyBackend.relation_names`.
_RELATION_NAMES: dict[type, set[str]] = {}
#: Column types PostgreSQL has no ``MIN`` or ``MAX`` of, even cast.
_SA_UNRANKABLE_TYPES = frozenset(
    {"JSON", "LargeBinary", "HSTORE", "TSVECTOR", "Geometry", "Geography", "Raster"}
)


class _PlannedLoad:
    """One relation in a query's load plan, with the relations under it.

    A relation that joins on one column a side has ``keys`` (the parent's
    attribute, the related row's column, and that column's attribute), and
    through an association table, ``link``: the table's column for each side.
    It can be read by a statement of its own: ``scope`` narrowed to the
    parents' keys. A scoped one always is, as a cache is marked only with what
    this library handed it: a loader option leaves alone a relation something
    else filled first, and whatever filled it, the cache reads the same. One
    with no such keys is loaded with the scope as its loader's ``criteria``
    and left unmarked, so its resolver reads it again. A to-many relation
    whose scope orders (``ordered``) or says more than a WHERE clause
    (``whole``) needs keys. ``token`` is the edge's own ``scope=``, which its
    relation cache is marked with. A scope carrying loader options other than
    ``with_loader_criteria`` may fill relations of the rows it reads
    (``eager``).
    """

    __slots__ = (
        "attr",
        "uselist",
        "mapper",
        "criteria",
        "scope",
        "token",
        "ordered",
        "whole",
        "eager",
        "keys",
        "link",
        "children",
    )

    def __init__(self, attr: Any, uselist: bool, mapper: Any, criteria: Any) -> None:
        self.attr = attr
        self.uselist = uselist
        self.mapper = mapper
        self.criteria = criteria
        self.scope: Callable[[Any], Any] | None = None
        self.token: Any = None
        self.ordered = False
        self.whole = False
        self.eager = False
        self.keys: tuple[str, Any, str] | None = None
        self.link: tuple[Any, Any] | None = None
        self.children: dict[str, _PlannedLoad] = {}

    @property
    def scoped(self) -> bool:
        return self.criteria is not None or self.scope is not None

    def reads_alone(self, every: bool = False) -> bool:
        """Whether a statement of its own reads it, not a loader option.

        With *every*, so does each to-many relation keyed on the related row.
        """
        return self.keys is not None and (
            self.scoped or (every and self.uselist and self.link is None)
        )


def _loader_options(
    level: dict[str, _PlannedLoad], parent: Any = None, *, hold_off: bool = False
) -> list[Any]:
    """One loader option per leaf; siblings branch from the same parent loader.

    A relation read by a statement of its own gets none, nor does what is
    below it: that statement carries those. With *hold_off* it gets
    ``lazyload``, so the mapper's own eager loading (``lazy="joined"``) leaves
    it for that statement rather than filling it unscoped. A statement whose
    options load anything else cannot take one: two strategies for one
    relation conflict.
    """
    from sqlalchemy.orm import joinedload, lazyload, selectinload

    chains: list[Any] = []
    for load in level.values():
        if load.reads_alone():
            if hold_off:
                chains.append(
                    lazyload(load.attr)
                    if parent is None
                    else parent.lazyload(load.attr)
                )
            continue
        attr = load.attr if load.criteria is None else load.attr.and_(load.criteria)
        if parent is None:
            loader = (selectinload if load.uselist else joinedload)(attr)
        else:
            loader = (parent.selectinload if load.uselist else parent.joinedload)(attr)
        chains.extend(
            _loader_options(load.children, loader, hold_off=hold_off) or [loader]
        )
    return chains


_KEYS_PER_STATEMENT = 500

#: Stands for the scope a planned relation is loaded with when its load does
#: not apply that scope, so a cache it fills is never marked as scoped.
_UNMARKED = object()


def _equates(join: Any, left: Any, right: Any) -> bool:
    return (left == right).compare(join) or (right == left).compare(join)


def _equates_only(join: Any, pairs: Any) -> bool:
    """Whether *join* says that each of *pairs* match, and nothing more."""
    from sqlalchemy.sql import operators
    from sqlalchemy.sql.elements import BooleanClauseList

    terms = (
        join.clauses
        if isinstance(join, BooleanClauseList) and join.operator is operators.and_
        else (join,)
    )
    return len(terms) == len(pairs) and all(
        any(_equates(term, *pair) for pair in pairs) for term in terms
    )


def _sa_joins_on_keys(prop: Any) -> bool:
    """Whether relationship *prop*'s join compares its key columns and no more."""
    if prop.secondary is None:
        return _equates_only(prop.primaryjoin, list(prop.local_remote_pairs))
    return _equates_only(prop.primaryjoin, prop.synchronize_pairs) and (
        _equates_only(prop.secondaryjoin, prop.secondary_synchronize_pairs)
    )


def _join_keys(rel: Any) -> tuple[Any, Any, tuple[Any, Any] | None] | None:
    """The columns a relation joins on, if that is all its join says.

    ``(the parent's column, the related row's column, link)``, where ``link``
    is ``None`` unless the relation goes through an association table, and
    then that table's columns for each. A relation whose join says more
    (``viewonly`` with a filter in its ``primaryjoin``) has none: only a
    loader reads the whole join.
    """
    if rel.secondary is None:
        pairs = list(rel.local_remote_pairs or ())
        if len(pairs) == 1 and _equates(rel.primaryjoin, *pairs[0]):
            return pairs[0][0], pairs[0][1], None
        return None
    if len(rel.synchronize_pairs) != 1 or len(rel.secondary_synchronize_pairs) != 1:
        return None
    parent, parent_link = rel.synchronize_pairs[0]
    related, related_link = rel.secondary_synchronize_pairs[0]
    if _equates(rel.primaryjoin, parent, parent_link) and _equates(
        rel.secondaryjoin, related, related_link
    ):
        return parent, related, (parent_link, related_link)
    return None


def _reads_alone_below(level: dict[str, _PlannedLoad]) -> bool:
    return any(
        load.reads_alone() or _reads_alone_below(load.children)
        for load in level.values()
    )


def _related_rows(rows: list[Any], name: str) -> list[Any]:
    """The rows *name* holds on each of *rows*, without loading anything."""
    found: list[Any] = []
    seen: set[int] = set()
    for row in rows:
        value = sa_inspect(row).dict.get(name)
        items = value if isinstance(value, (list, set, tuple)) else [value]
        for item in items:
            if item is not None and id(item) not in seen:
                seen.add(id(item))
                found.append(item)
    return found


def _held(row: Any, name: str) -> Any:
    """What *name* holds on *row*: the collection, the related row or ``None``."""
    return sa_inspect(row).dict.get(name)


def _keep_only(rows: list[Any], name: str, load: _PlannedLoad, kept: set[int]) -> None:
    """Leave in *name* on each of *rows* only the related rows in *kept*.

    A relation with changes the session has not flushed is the app's to keep;
    its resolver reads it again under the scope instead. One marked as loaded
    with its scope stays marked, for what it holds now.
    """
    from sqlalchemy.orm.attributes import set_committed_value

    from strawberry_orm.lazy_resolution import (
        mark_relations_scoped,
        relation_cache_is_scoped,
    )

    for row in rows:
        state = sa_inspect(row)
        held = state.dict.get(name)
        if held is None or state.attrs[name].history.has_changes():
            continue
        items = list(held) if isinstance(held, (list, set, tuple)) else [held]
        if all(id(item) in kept for item in items):
            continue
        marked = relation_cache_is_scoped(row, name, scope=load.token, held=_held)
        remaining = [item for item in items if id(item) in kept]
        set_committed_value(
            row, name, remaining if load.uselist else next(iter(remaining), None)
        )
        if marked:
            mark_relations_scoped([row], [name], scope=load.token, held=_held)


def _holds(rows: list[Any], name: str, load: _PlannedLoad) -> bool:
    """Whether every row has *name* loaded, by a scoped load if it needs one."""
    from strawberry_orm.lazy_resolution import relation_cache_is_scoped

    return all(
        name not in sa_inspect(row).unloaded
        and (
            not load.scoped
            or relation_cache_is_scoped(row, name, scope=load.token, held=_held)
        )
        for row in rows
    )


def _unloaded_levels(
    model: type, rows: list[Any], level: dict[str, _PlannedLoad]
) -> list[tuple[type, list[Any], dict[str, _PlannedLoad]]]:
    """Cut *level* down to what *rows* do not hold: ``(model, rows, level)``.

    A relation every row holds is dropped. Whether or not it is, what is under
    it is asked of the rows it holds, so only a missing level is read. A row a
    write built holds what the write set on it, which no load fills again,
    so nothing else would load below it. Parents come first.
    """
    missing: dict[str, _PlannedLoad] = {}
    below: list[tuple[type, list[Any], dict[str, _PlannedLoad]]] = []
    for name, load in level.items():
        if not _holds(rows, name, load):
            missing[name] = load
        children = _related_rows(rows, name)
        if children and load.children:
            below.extend(_unloaded_levels(load.mapper.class_, children, load.children))
    if missing:
        return [(model, rows, missing), *below]
    return below


def _adopt(rows: list[Any], read: list[Any], keys: list[Any], names: Any) -> None:
    """Give rows in no session the relations a re-read loaded onto copies.

    A row in the session that re-read it is the very object read, so only a
    detached row differs from what came back.
    """
    from sqlalchemy.orm.attributes import set_committed_value

    by_key = {_key_value(copy, keys): copy for copy in read}
    for row in rows:
        copy = by_key.get(_key_value(row, keys))
        if copy is None or copy is row:
            continue
        loaded = sa_inspect(copy).dict
        for name in names:
            value = loaded.get(name)
            set_committed_value(
                row, name, list(value) if isinstance(value, list) else value
            )


def _hand_over(
    handed: list[tuple[Any, list[Any]]], name: str, load: _PlannedLoad
) -> None:
    """Give each row its related rows under *name*, and mark what it now holds."""
    from sqlalchemy.orm.attributes import set_committed_value

    from strawberry_orm.lazy_resolution import mark_relations_scoped

    for row, related in handed:
        set_committed_value(
            row, name, related if load.uselist else next(iter(related), None)
        )
    if load.scoped:
        mark_relations_scoped(
            [row for row, _related in handed], [name], scope=load.token, held=_held
        )


def _relation_load(model: type, name: str) -> _PlannedLoad:
    """A load of relation *name* of *model*, with its keys if it has them."""
    mapper = sa_inspect(model)
    rel = mapper.relationships[name]
    load = _PlannedLoad(
        attr=getattr(model, name), uselist=rel.uselist, mapper=rel.mapper, criteria=None
    )
    join_keys = _join_keys(rel)
    if join_keys is not None:
        local, remote, load.link = join_keys
        load.keys = (
            mapper.get_property_by_column(local).key,
            remote,
            rel.mapper.get_property_by_column(remote).key,
        )
    return load


def _primary_key(value: Any) -> Any:
    return getattr(value, "id", getattr(value, "pk", None))


def _invoke_aggregate_handler(
    handler: Callable[..., Any],
    columns: Any,
    *,
    info: Any = None,
) -> Any:
    """Call a ``@aggregate_field`` handler with ``(self, columns)``."""
    import inspect as _inspect

    sig = _inspect.signature(handler)
    kwargs: dict[str, Any] = {}
    if "info" in sig.parameters:
        kwargs["info"] = info
    return handler(None, columns, **kwargs)


class _LoadPlanner(Planner):
    """Plans loader options, and the statements of their own some relations need.

    Also records each relation it loads, with the ``scope=`` its load
    applies, or ``_UNMARKED`` when the load does not apply the scope.
    """

    def __init__(self, backend: Any, store: Any, info: Any) -> None:
        super().__init__(backend, store, info)
        self.edges: list[tuple[type, str, Any]] = []
        self._scoped: dict[tuple[type, str, int], _PlannedLoad] = {}

    def relation(self, model: type, name: str) -> Relation | None:
        mapper = sa_inspect(model)
        if name not in mapper.relationships:
            return None
        rel = mapper.relationships[name]
        return Relation(name, rel.mapper.class_, rel)

    def build(
        self, model: type, key: str, load: Any, scope: Any, owner: str
    ) -> _PlannedLoad:
        rel = load.relation.detail
        scoped = self._scoped.get((model, key, id(scope)))
        if scoped is None:
            scoped = self._scoped[(model, key, id(scope))] = self._scope_load(
                model, rel, key, scope, owner
            )
        planned = _PlannedLoad(
            attr=getattr(sa_inspect(model).entity, key),
            uselist=rel.uselist,
            mapper=rel.mapper,
            criteria=scoped.criteria,
        )
        for name in ("scope", "token", "ordered", "whole", "eager", "keys", "link"):
            setattr(planned, name, getattr(scoped, name))
        self.edges.append(
            (
                model,
                key,
                planned.token
                if planned.criteria is not None or planned.reads_alone()
                else _UNMARKED,
            )
        )
        return planned

    def _scope_load(
        self, model: type, rel: Any, key: str, field_scope: Any, owner: str
    ) -> _PlannedLoad:
        """A load of *rel* scoped by the related type's ``scope_rows`` and *field_scope*.

        A loader option carries only a WHERE clause, so it carries the scope
        (``criteria``) only when that is all the scope says. One that says
        more is read whole, by a statement of its own narrowed to the
        parents' keys, and a relation with no such keys refuses it.
        """
        from sqlalchemy import select as sa_select

        info = self.info
        load = _PlannedLoad(
            attr=None, uselist=rel.uselist, mapper=rel.mapper, criteria=None
        )
        join_keys = _join_keys(rel)
        if join_keys is not None:
            local, remote, load.link = join_keys
            load.keys = (
                sa_inspect(model).get_property_by_column(local).key,
                remote,
                rel.mapper.get_property_by_column(remote).key,
            )
        related_entity = rel.mapper.class_
        get_qs = self.backend._type_querysets.get(related_entity)
        if get_qs is None and field_scope is None:
            return load

        call_row_scope = self.backend.call_row_scope

        def scope(stmt: Any) -> Any:
            if get_qs is not None:
                stmt = call_row_scope(get_qs, stmt, info)
            if field_scope is not None:
                stmt = call_row_scope(field_scope, stmt, info)
            return stmt

        scoped = scope(sa_select(related_entity))
        load.scope = scope
        load.token = field_scope
        load.eager = not _only_criteria(scoped)
        if load.keys is not None:
            load.ordered = load.uselist and bool(scoped._order_by_clauses)
        if _says_only_where(scoped, related_entity):
            load.criteria = scoped.whereclause
            return load
        if load.keys is None:
            raise ValueError(
                f"Cannot load {owner}.{key} with the row scope of "
                f"{related_entity.__name__}: the scope does more than a "
                f".where() on {related_entity.__name__}'s own columns (a "
                f"join, a nested select, raw SQL or loader options), and "
                f"this relation does not join on one column, so the scope "
                f"cannot be applied to it whole. Write the scope as a "
                f".where() on those columns, or read this relation in a "
                f"resolver of your own."
            )
        load.whole = True
        return load


class SQLAlchemyBackend(BaseBackend):
    """Backend adapter for SQLAlchemy."""

    def __init__(
        self,
        *,
        dialect: str = "postgresql",
        session_getter: Callable[..., Any] | None = None,
        filter_overrides: dict[type, type] | None = None,
        max_filter_depth: int = 10,
        max_filter_branches: int = 50,
        enable_regex_filters: bool = False,
        max_in_list_size: int = 500,
        offload_sync_session: bool = False,
        field_order: Callable[[type, list[str]], Iterable[str]] | None = None,
        **kwargs: Any,
    ) -> None:
        kwargs["filter_overrides"] = filter_overrides or {}
        super().__init__(**kwargs)
        self._dialect = dialect
        self._session_getter = session_getter
        self._offload_sync_session = offload_sync_session
        self._field_order = field_order
        self._max_filter_depth = max_filter_depth
        self._max_filter_branches = max_filter_branches
        self._enable_regex_filters = enable_regex_filters
        self._max_in_list_size = max_in_list_size

    # -- Introspection -------------------------------------------------------

    def _introspect_model(
        self, model: type
    ) -> list[tuple[str, type, bool, type | None]]:
        """Return (field_name, python_type, is_relation, related_model) for each
        column and relationship on an SQLAlchemy mapped class.

        Columns come first, then relations, unless ``field_order=`` reorders
        them; any name it leaves out follows the ones it lists.
        """
        fields = _introspect_sa_model(model)
        if self._field_order is None:
            return fields
        by_name = {field[0]: field for field in fields}
        ordered = [
            by_name.pop(name)
            for name in self._field_order(model, list(by_name))
            if name in by_name
        ]
        return ordered + list(by_name.values())

    def _required_columns(self, model: type) -> set[str]:
        mapper = sa_inspect(model)
        # A parent's relation sets its child's key, which only a ForeignKey
        # would tell from a plain column of the child.
        set_by_parents = {
            remote
            for related in mapper.registry.mappers
            for rel in related.relationships
            if rel.direction.name == "ONETOMANY" and not rel.viewonly
            for _, remote in rel.local_remote_pairs
            if not remote.foreign_keys
        }
        # The mapper counts its own versions, and a mapped dataclass calls a
        # ``default_factory`` the column knows nothing of.
        filled = set_by_parents | {mapper.version_id_col}
        made = {
            name
            for name, field in getattr(model, "__dataclass_fields__", {}).items()
            if field.default_factory is not dataclasses.MISSING
        }
        return {
            prop.key
            for prop in mapper.column_attrs
            # A joined-table child's key is also its parent row's, which may
            # number it.
            if all(_sa_needs_value(column) for column in prop.columns)
            and filled.isdisjoint(prop.columns)
            and prop.key not in made
        }

    def _get_pk_names(self, model: type) -> set[str]:
        return _get_sa_pk_names(model)

    def _row_keys(self, model: type) -> set[str]:
        mapper = sa_inspect(model)
        # A joined-inheritance child's own key column may be named apart from
        # the base table's.
        keys = _get_sa_pk_names(model) | {
            prop.key
            for prop in mapper.column_attrs
            if any(getattr(column, "primary_key", False) for column in prop.columns)
        }
        keys.update(
            rel.key
            for rel in mapper.relationships
            if rel.direction.name == "MANYTOONE"
            and any(column.primary_key for column in rel.local_columns)
        )
        return keys | self._model_keys(model)

    def _model_keys(self, model: type) -> set[str]:
        from sqlalchemy.sql import visitors

        mapper = sa_inspect(model)
        # A discriminator can be an expression, so every column it reads picks
        # the model, and a subclass can declare one of its own under its base's.
        picking = {
            element
            for related in (*mapper.iterate_to_root(), *mapper.self_and_descendants)
            if related.polymorphic_on is not None
            for element in visitors.iterate(related.polymorphic_on)
        }
        keys = {
            prop.key
            for prop in mapper.column_attrs
            if picking.intersection(prop.columns)
        }
        keys.update(
            rel.key
            for rel in mapper.relationships
            if rel.direction.name == "MANYTOONE"
            and picking.intersection(rel.local_columns)
        )
        return keys

    def _link_key_columns(self, model: type) -> set[str]:
        from sqlalchemy import inspect as sa_inspect

        mapper = sa_inspect(model)
        # A joined-inheritance child's key is a foreign key to its own row.
        own_row = {
            prop.key
            for prop in mapper.column_attrs
            for column in prop.columns
            for fk in column.foreign_keys
            if any(fk.column is other for other in prop.columns)
        }
        return (super()._link_key_columns(model) - own_row) | {
            mapper.get_property_by_column(column).key
            for rel in mapper.relationships
            if rel.direction.name == "MANYTOONE"
            for column in rel.local_columns
        }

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

            from sqlalchemy import inspect as sa_inspect

            mapper = sa_inspect(model)

            col_types: dict[str, type] = {}
            for prop in mapper.column_attrs:
                col = prop.columns[0]
                py_type = _sa_python_type(col.type)
                if col.nullable:
                    py_type = py_type | None
                col_types[prop.key] = py_type

            rel_names = {rel.key for rel in mapper.relationships}

            # PEP 563: resolve string annotations on get_type_hints
            annotations = getattr(cls, "__annotations__", {}).copy()
            try:
                import typing as _t

                resolved = _t.get_type_hints(
                    cls,
                    localns={
                        "auto": strawberry.auto,
                        **{k: v for k, v in vars(cls).items()},
                    },
                    include_extras=True,
                )
                for k in list(annotations):
                    if k in resolved:
                        annotations[k] = resolved[k]
            except Exception:
                pass
            cls.__annotations__ = annotations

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

            # SA-specific: relation resolvers for list fields
            for field_name, ann in cls.__annotations__.items():
                if field_name in vars(cls):
                    continue
                if field_name not in rel_names:
                    continue
                rel = mapper.relationships[field_name]
                rel_model = rel.mapper.class_
                el_type = extract_element_type(ann)
                if el_type is None:
                    # A to-one relation. Nothing to generate arguments from,
                    # but it still needs a resolver so the scope is applied.
                    setattr(
                        cls,
                        field_name,
                        _make_sa_plain_rel_resolver(
                            self, field_name, model, rel_model, ann, uselist=False
                        ),
                    )
                    continue
                f_type, o_type = self._relation_inputs(cls, field_name, el_type)
                if f_type is None and o_type is None:
                    # No arguments to generate, but the relation still needs a
                    # resolver: the default attribute read would emit an
                    # unscoped lazy SELECT whenever the parents arrive already
                    # materialized.
                    setattr(
                        cls,
                        field_name,
                        _make_sa_plain_rel_resolver(
                            self, field_name, model, rel_model, ann
                        ),
                    )
                    continue
                setattr(
                    cls,
                    field_name,
                    _make_sa_rel_resolver(
                        self,
                        field_name,
                        model,
                        rel_model,
                        f_type,
                        o_type,
                    ),
                )

            self._check_lazy_relation_fields(cls, model, cls.__annotations__)
            return self._finalize_type(cls, model, type_name, name)

        return decorator

    def apply_ref_list(
        self,
        instance: Any,
        field: str,
        refs: list[Any],
        info: Any,
        *,
        authorize: Callable[..., bool] | None = None,
    ) -> Any:
        session = self._get_session(info)
        if self._is_async_session(session):
            return self._apply_ref_list_async(
                session,
                instance,
                field,
                refs,
                info,
                authorize=authorize,
            )

        return self._apply_ref_list_sync(
            session,
            instance,
            field,
            refs,
            info,
            authorize,
        )

    # -- Upserts -------------------------------------------------------------

    def apply_upsert(
        self, payload: Any, info: Any, *, authorize: Callable[..., bool] | None = None
    ) -> Any:
        from strawberry_orm.upserts import run_sync

        session = self._get_session(info)
        writer = self._upsert_writer(info, authorize)
        if self._is_async_session(session):
            return self._apply_upsert_async(session, writer, payload)
        writer.validate_root(payload)
        model = type(payload).__orm_model__
        with (
            _reads_where_writes_go(session, model),
            _database_errors(WRITE_REFUSED),
            session.begin_nested() as savepoint,
        ):
            writer._ops.write_in(savepoint)
            return run_sync(writer.apply_root(payload))

    async def _apply_upsert_async(self, session: Any, writer: Any, payload: Any) -> Any:
        from strawberry_orm.upserts import run_async

        writer.validate_root(payload)
        model = type(payload).__orm_model__
        with _reads_where_writes_go(session, model), _database_errors(WRITE_REFUSED):
            async with session.begin_nested() as savepoint:
                writer._ops.write_in(savepoint)
                return await run_async(writer.apply_root(payload))

    def _upsert_ops(self, info: Any) -> Any:
        return _SQLAlchemyUpsertOps(self, self._get_session(info), info)

    def _upsert_relation_spec(self, model: type, field: str) -> Any:
        from strawberry_orm.mutations import _sqlalchemy_relation_specs

        return _sqlalchemy_relation_specs(model, self._row_keys)[field]

    def _upsert_lookup(
        self, repo: Any, model: type, query: dict[str, Any], info: Any
    ) -> Any:
        from sqlalchemy import select

        from strawberry_orm.repo import _get_sa_pk_column

        conditions = [
            (_get_sa_pk_column(model) if name == "id" else getattr(model, name))
            == value
            for name, value in query.items()
        ]
        stmt = self.call_repo_scope(repo, select(model).where(*conditions), info)
        return self._scope_writes(stmt, repo, model, info).limit(2)

    def _scope_writes(self, stmt: Any, repo: Any, model: type, info: Any) -> Any:
        """*stmt* over *model*, less the rows another repo governing them hides.

        A *model* row is a row of each class it inherits, and one a subclass's
        table holds, below *model* or beside it, is that subclass's too,
        whether a read of *model* hands it back as the subclass or as a
        *model* row (see ``classes_holding``); the writer reads it as absent
        unless each of their repos shows it (see ``UpsertWriter._owned``).
        Counted, a row one of them hides would make a match ambiguous, and so
        tell the caller it exists.
        """
        from sqlalchemy import or_, select

        def shown(cls: type, own: Any) -> Any:
            return _kept_keys(self.call_repo_scope(own, select(cls), info))

        keys = _get_sa_pk_columns(model)
        bases = self.models_inherited(model)[:-1]
        for base, own in self.classes_written_apart(repo, bases).items():
            stmt = stmt.where(_whole_key_in(keys, shown(base, own)))
        mapper = sa_inspect(model)
        returned = _returned_as_themselves(mapper)
        apart = self.classes_written_apart(
            repo,
            [
                sub.class_
                for sub in mapper.self_and_descendants
                if sub is not mapper
                and sub in returned
                and self._holds_rows_of(model, sub.class_)
            ]
            + self.classes_holding(model),
        )
        for cls, own in apart.items():
            stmt = stmt.where(
                or_(
                    ~_whole_key_in(keys, _kept_keys(select(cls))),
                    _whole_key_in(keys, shown(cls, own)),
                )
            )
        return stmt

    def _find_for_upsert(
        self, repo: Any, model: type, query: dict[str, Any], info: Any
    ) -> Any:
        session = self._get_session(info)
        if self._is_async_session(session):
            return self._find_for_upsert_async(repo, model, query, info)
        rows = session.execute(self._upsert_lookup(repo, model, query, info))
        return self._single_upsert_match(model, list(rows.scalars().all()))

    async def _find_for_upsert_async(
        self, repo: Any, model: type, query: dict[str, Any], info: Any
    ) -> Any:
        session = self._get_session(info)
        rows = await session.execute(self._upsert_lookup(repo, model, query, info))
        return self._single_upsert_match(model, list(rows.scalars().all()))

    def _write_rows(self, model: type) -> Any:
        from sqlalchemy import select

        return select(model)

    def _upsert_lookup_many(
        self, repo: Any, model: type, lookups: list[dict[str, Any]], info: Any
    ) -> Any:
        """``_upsert_lookup`` for every one of *lookups*, which share their fields."""
        from sqlalchemy import select, tuple_

        from strawberry_orm.repo import _get_sa_pk_column

        names = list(lookups[0])
        columns = [
            _get_sa_pk_column(model) if name == "id" else getattr(model, name)
            for name in names
        ]
        if len(columns) == 1:
            matched = columns[0].in_([lookup[names[0]] for lookup in lookups])
        else:
            matched = tuple_(*columns).in_(
                [tuple(lookup[name] for name in names) for lookup in lookups]
            )
        stmt = self.call_repo_scope(repo, select(model).where(matched), info)
        stmt = self._scope_writes(stmt, repo, model, info)
        return stmt.limit(self._batch_limit(lookups))

    def _matched_lookups(
        self, model: type, lookups: list[dict[str, Any]], rows: list[Any]
    ) -> list[list[Any] | None]:
        from strawberry_orm.upserts import match_lookups

        def value_of(row: Any, name: str) -> Any:
            if name == "id":
                identity = sa_inspect(row).identity
                return identity[0] if len(identity) == 1 else identity
            return getattr(row, name)

        return match_lookups(lookups, rows, value_of, limit=self._batch_limit(lookups))

    def _find_many_for_upsert(
        self, repo: Any, model: type, lookups: list[dict[str, Any]], info: Any
    ) -> Any:
        session = self._get_session(info)
        if self._is_async_session(session):
            return self._find_many_for_upsert_async(repo, model, lookups, info)
        stmt = self._upsert_lookup_many(repo, model, lookups, info)
        rows = list(session.execute(stmt).scalars().all())
        return self._matched_lookups(model, lookups, rows)

    async def _find_many_for_upsert_async(
        self, repo: Any, model: type, lookups: list[dict[str, Any]], info: Any
    ) -> Any:
        session = self._get_session(info)
        if not self._is_async_session(session):
            return self._find_many_for_upsert(repo, model, lookups, info)
        stmt = self._upsert_lookup_many(repo, model, lookups, info)
        rows = list((await session.execute(stmt)).scalars().all())
        return self._matched_lookups(model, lookups, rows)

    def _get_many_stmt(self, repo: Any, model: type, pks: list[Any], info: Any) -> Any:
        from sqlalchemy import select

        from strawberry_orm.repo import _get_sa_pk_column

        stmt = select(model).where(_get_sa_pk_column(model).in_(pks))
        return self.call_repo_scope(repo, stmt, info).limit(self._batch_limit(pks))

    def _get_many(self, repo: Any, model: type, pks: list[Any], info: Any) -> Any:
        from strawberry_orm.repo import _sa_sync_session

        if len(sa_inspect(model).primary_key) != 1:
            return [repo._get(model, pk, info) for pk in pks]
        session = _sa_sync_session(self, info)
        rows = list(
            session.execute(self._get_many_stmt(repo, model, pks, info)).scalars().all()
        )
        found, unknown = self._rows_by_key(repo, model, pks, rows, _sa_identity)
        for index in unknown:
            found[index] = repo._get(model, pks[index], info)
        return found

    async def _get_many_async(
        self, repo: Any, model: type, pks: list[Any], info: Any
    ) -> Any:
        session = self._get_session(info)
        if not self._is_async_session(session):
            return self._get_many(repo, model, pks, info)
        if len(sa_inspect(model).primary_key) != 1:
            return [await repo._get_async(model, pk, info) for pk in pks]
        result = await session.execute(self._get_many_stmt(repo, model, pks, info))
        found, unknown = self._rows_by_key(
            repo, model, pks, list(result.scalars().all()), _sa_identity
        )
        for index in unknown:
            found[index] = await repo._get_async(model, pks[index], info)
        return found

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
        query = _read_as_model(query, model)
        with self.filtering(model, info):
            clause, query = _build_sa_filter(
                filter_input,
                model,
                query=query,
                info=info,
                backend=self,
                max_depth=self._max_filter_depth,
                max_branches=self._max_filter_branches,
                enable_regex=self._enable_regex_filters,
                max_in_list_size=self._max_in_list_size,
            )
        if clause is not None:
            query = query.where(clause)
        return query

    def apply_ordering(
        self, query: Any, order_input: Any, model: type, info: Any = None
    ) -> Any:
        from strawberry_orm.grouping import SetOrder, order_terms

        clauses: list[Any] = []
        joins: list[Any] = []
        query = _read_as_model(query, model)
        # The client's order replaces the statement's own, as a Django or
        # Tortoise ``order_by()`` does; SQLAlchemy's appends to it.
        own_order = query._order_by_clauses
        query = query.order_by(None)
        for term in order_terms(self, model, order_input):
            if isinstance(term, SetOrder):
                clause, rows = self._set_order(model, term, info)
                clauses.append(clause)
                query = _carrying(query, rows)
                continue
            entry_clauses, entry_joins, query = _build_sa_ordering(
                term, model, query=query, backend=self
            )
            clauses.extend(entry_clauses)
            joins.extend(entry_joins)
        seen: set[str] = set()
        for join_prop in joins:
            key = str(join_prop)
            if key not in seen:
                seen.add(key)
                query = query.join(join_prop, isouter=True)
        if clauses:
            query = query.order_by(*clauses)
        elif not query._order_by_clauses:
            query = query.order_by(*own_order)
        return query

    # -- Grouping / aggregation -----------------------------------------------

    def apply_aggregation(
        self, query: Any, info: Any, aggregate_meta: AggregateMeta
    ) -> Any:
        from sqlalchemy import func, select

        requested = requested_aggregates(info, "aggregates", aggregate_meta) or {}
        if not requested and not aggregate_meta.custom_fields:
            return aggregate_meta.aggregates_type(count=0)

        subq = _unordered(query).subquery()
        agg_cols: list[Any] = []
        # The subquery's columns are keyed by their names in the database,
        # which can belong to another attribute than the one of that name.
        attrs = sa_inspect(self.query_model(query)).mapper.column_attrs

        if requested.get("count"):
            agg_cols.append(func.count().label("_count"))
        for func_name in _AGGREGATES:
            for fname in requested.get(func_name, []):
                prop = attrs.get(fname)
                col = prop and subq.corresponding_column(prop.columns[0])
                if col is not None:
                    agg_cols.append(
                        _sa_aggregate(func_name, col, self._dialect).label(
                            f"_{func_name}_{fname}"
                        )
                    )

        for field_name, handler, _rtype in aggregate_meta.custom_fields:
            expr = _invoke_aggregate_handler(handler, subq.c, info=info)
            if expr is not None:
                agg_cols.append(expr.label(f"_custom_{field_name}"))

        if not agg_cols:
            return aggregate_meta.build_aggregates(None, requested)

        stmt = _carrying(select(*agg_cols).select_from(subq), query)
        session = self._get_session(info)
        if self._is_async_session(session):
            return self._apply_aggregation_async(
                session, stmt, aggregate_meta, requested
            )

        def aggregate() -> Any:
            return aggregate_meta.build_aggregates(
                session.execute(stmt).one(), requested
            )

        return self._run_sync(aggregate)

    async def _apply_aggregation_async(
        self, session: Any, stmt: Any, meta: AggregateMeta, requested: dict
    ) -> Any:
        with _database_errors():
            result = await session.execute(stmt)
            row = result.one()
        return meta.build_aggregates(row, requested)

    def relation_hop(self, model: type, relation: str) -> Any:
        from strawberry_orm.grouping import GroupHop

        prop = sa_inspect(model).relationships[relation]
        return GroupHop(
            relation=relation,
            model=model,
            target=prop.mapper.class_,
            many=bool(prop.uselist),
        )

    def relation_joins_on_keys(self, model: type, relation: str) -> bool:
        return _sa_joins_on_keys(sa_inspect(model).relationships[relation])

    def apply_grouping(
        self,
        query: Any,
        paths: list[Any],
        info: Any,
        aggregate_meta: AggregateMeta,
        *,
        order_input: Any | None = None,
    ) -> Any:
        from strawberry_orm.grouping import build_group, within_max_groups

        model = aggregate_meta.model
        requested = (
            requested_aggregates(info, "groups.aggregates", aggregate_meta) or {}
        )
        stmt, values = self._grouped_select(query, model, paths, info)
        aggregates = _build_sa_agg_cols(
            model,
            requested,
            custom_fields=aggregate_meta.custom_fields,
            info=info,
            dialect=self._dialect,
        )
        clauses, joins, carried = _sa_connection_ordering(
            query, order_input, model, backend=self, info=info
        )
        stmt = _carrying(stmt, *carried)
        for join in joins:
            stmt = stmt.outerjoin(join)
        firsts, ordering = _sa_group_ordering(clauses, self._dialect)
        keys = list(values.values())
        stmt = (
            stmt.add_columns(*aggregates, *firsts)
            .group_by(*keys)
            .order_by(*ordering, *keys)
            .limit(self._max_groups + 1)
        )
        return self._execute_then(
            info,
            stmt,
            lambda result: [
                build_group(
                    aggregate_meta,
                    paths,
                    row._mapping,
                    requested,
                    max_key_rows=self._max_group_key_rows,
                )
                for row in within_max_groups(result.all(), self._max_groups)
            ],
        )

    def batch_group_items(
        self,
        query: Any,
        paths: list[Any],
        info: Any,
        model: type,
        *,
        per_group_limit: int,
        order_input: Any | None = None,
        per_group_offset: int = 0,
    ) -> Any:
        from collections import defaultdict

        from sqlalchemy import func, select
        from sqlalchemy.orm import aliased

        from strawberry_orm.grouping import key_tuple

        stmt, values = self._grouped_select(query, model, paths, info)
        clauses, joins, carried = _sa_connection_ordering(
            query, order_input, model, backend=self, info=info
        )
        stmt = _carrying(stmt, *carried)
        for join in joins:
            stmt = stmt.outerjoin(join)
        clauses += _missing_pk(clauses, model)
        rn = func.row_number().over(
            partition_by=list(values.values()), order_by=clauses
        )
        ranked = stmt.add_columns(model, rn.label("_rn")).subquery()
        row = aliased(model, ranked)
        page = _carrying(
            select(row, *(ranked.c[alias] for alias in values))
            .where(
                ranked.c._rn > per_group_offset,
                ranked.c._rn <= per_group_offset + per_group_limit,
            )
            # Ordered by the row number so each group comes back in the order
            # the window put it in; without it the rows arrive however the
            # database found them and the requested order is lost.
            .order_by(ranked.c._rn),
            stmt,
        )

        def collect(result: Any) -> dict[tuple, list[Any]]:
            items_by_key: dict[tuple, list[Any]] = defaultdict(list)
            for found in result.all():
                key = key_tuple(paths, found._mapping)
                items_by_key[key].append(found[0])
            return dict(items_by_key)

        return self._execute_then(info, page, collect)

    def group_memberships(
        self, query: Any, paths: list[Any], pks: list[Any], info: Any
    ) -> Any:
        from collections import defaultdict

        from strawberry_orm.grouping import key_tuple

        model = self.query_model(query)
        keys = _get_sa_pk_columns(model)
        labels = [f"_pk{index}" for index in range(len(keys))]
        stmt, _values = self._grouped_select(query, model, paths, info)
        stmt = stmt.add_columns(
            *(key.label(label) for key, label in zip(keys, labels, strict=True))
        ).where(_whole_key_in(keys, pks))

        def collect(result: Any) -> dict[Any, set[tuple]]:
            found: dict[Any, set[tuple]] = defaultdict(set)
            for row in result.all():
                values = tuple(row._mapping[label] for label in labels)
                pk = values[0] if len(values) == 1 else values
                found[pk].add(key_tuple(paths, row._mapping))
            return dict(found)

        return self._execute_then(info, stmt, collect)

    def _execute_then(self, info: Any, stmt: Any, finish: Any) -> Any:
        """Run *stmt* on the request's session and hand the result to *finish*."""
        session = self._get_session(info)
        if self._is_async_session(session):

            async def run() -> Any:
                with _database_errors():
                    return finish(await session.execute(stmt))

            return run()
        return self._run_sync(lambda: finish(session.execute(stmt)))

    def _grouped_select(
        self, query: Any, model: type, paths: list[Any], info: Any
    ) -> tuple[Any, dict[str, Any]]:
        """A select over *query*'s rows, once per key, with every path's value.

        Returns the select, whose only columns are the path values labelled by
        their aliases, and those values by alias. Each hop is an outer join to
        the related type's scoped rows, so a hidden related row reads as
        ``None``, as it does on the type. Across a to-many hop the join is to
        the visible rows alone, leaving one ``None`` row for a parent with none.
        """
        from sqlalchemy import and_, select

        keys = _get_sa_pk_columns(model)
        own = _kept_keys(query).order_by(None)
        stmt = _carrying(
            select().select_from(model).where(_whole_key_in(keys, own)), query
        )
        joined: dict[tuple[str, ...], Any] = {}
        values: dict[str, Any] = {}
        for path in paths:
            entity: Any = model
            chain: tuple[str, ...] = ()
            for hop in path.hops:
                chain = (*chain, hop.relation)
                if chain not in joined:
                    joined[chain], stmt = self._join_hop(stmt, entity, hop, info)
                entity = joined[chain]
            if path.through is not None:
                expr, rows = self._together(
                    model, path, info, limit=self._max_group_key_rows + 1
                )
                stmt = _carrying(stmt, rows)
            elif path.custom is not None:
                expr = invoke_custom_callback(
                    path.custom, path.owner, query=query, value=path.value, info=info
                )
                if isinstance(expr, tuple):
                    expr = expr[0]
            else:
                expr = getattr(entity, path.column)
                if path.interval is not None:
                    expr = _truncate(expr, path.interval, self._dialect)
            values[path.alias] = expr.label(path.alias)
        if any(hop.many for path in paths for hop in path.hops):
            # A row joined to two related rows with the same values would be
            # grouped twice under one key, so its keys are taken once each.
            labelled = {f"_orm_pk{i}": key for i, key in enumerate(keys)}
            pairs = (
                stmt.add_columns(
                    *(key.label(label) for label, key in labelled.items()),
                    *values.values(),
                )
                .distinct()
                .subquery()
            )
            same_row = and_(*(pairs.c[label] == key for label, key in labelled.items()))
            stmt = _carrying(select().select_from(model).join(pairs, same_row), stmt)
            values = {alias: pairs.c[alias] for alias in values}
        return stmt.add_columns(*values.values()), values

    def _together(
        self, model: type, path: Any, info: Any, *, limit: int | None = None
    ) -> tuple[Any, Any]:
        """The related rows *path* reads of each row of *model*, as JSON text.

        The rows the caller may see, their columns in an array each, distinct
        and sorted so a set of rows reads as the same text wherever it is
        read; ``[]`` for none. PostgreSQL sorts again inside the aggregate,
        which alone it promises to keep; SQLite keeps an ordered subquery's.
        At most *limit* of them are read: a group key is refused past
        ``max_group_key_rows`` rows, and reading one more tells it so.

        Comes with the statement for those rows, which the statement the text
        goes in has to carry the row criteria of.
        """
        from sqlalchemy import Text, and_, cast, func, literal_column, select
        from sqlalchemy.dialects.postgresql import aggregate_order_by
        from sqlalchemy.orm import aliased

        hop = path.through
        restrict = self.relation_scope(hop.model, hop.relation, info)
        rows = select(hop.target)
        if restrict is not None:
            rows = restrict(rows, info)
        visible = aliased(hop.target, rows.subquery())
        target = sa_inspect(hop.target)
        columns = [
            (
                getattr(visible, column)
                if interval is None
                else _truncate(getattr(visible, column), interval, self._dialect)
            ).label(f"_orm_c{index}")
            for index, (column, interval) in enumerate(
                zip(path.columns, path.intervals, strict=True)
            )
        ]

        def on_visible(column: Any) -> Any:
            return getattr(visible, target.get_property_by_column(column).key)

        prop = sa_inspect(hop.model).relationships[hop.relation]
        if prop.secondary is None:
            linked = select(*columns).where(
                *(
                    on_visible(remote) == local
                    for local, remote in prop.local_remote_pairs
                )
            )
        else:
            link = prop.secondary.alias()
            linked = (
                select(*columns)
                .select_from(visible)
                .join(
                    link,
                    and_(
                        *(
                            on_visible(column) == link.c[secondary.key]
                            for column, secondary in prop.secondary_synchronize_pairs
                        )
                    ),
                )
                .where(
                    *(
                        link.c[secondary.key] == parent
                        for parent, secondary in prop.synchronize_pairs
                    )
                )
            )
        found = linked.distinct().order_by(*columns).limit(limit)
        found = found.correlate(model).subquery("_orm_t")
        if self._dialect == "sqlite":
            together = func.json_group_array(func.json_array(*found.c))
        elif self._dialect == "postgresql":
            together = cast(
                func.json_agg(
                    aggregate_order_by(func.json_build_array(*found.c), *found.c)
                ),
                Text,
            )
        else:
            raise ValueError(
                f"Grouping or ordering by objects: is supported on PostgreSQL "
                f"and SQLite, not {self._dialect}."
            )
        together = func.coalesce(
            select(together).select_from(found).scalar_subquery(),
            literal_column("'[]'"),
        )
        return together, rows

    def _set_order(self, model: type, by_set: Any, info: Any) -> tuple[Any, Any]:
        """The clause a ``SetOrder`` orders by: the text its set groups under.

        Comes with the statement whose row criteria the ordered one carries.
        """
        together, rows = self._together(model, by_set.path, info)
        return (together.desc() if by_set.descending else together.asc()), rows

    def _join_hop(self, stmt: Any, entity: Any, hop: Any, info: Any) -> Any:
        """Outer-join *hop*'s related rows the caller may see onto *stmt*."""
        from sqlalchemy import and_, select
        from sqlalchemy.orm import aliased

        restrict = self.relation_scope(hop.model, hop.relation, info)
        rows = select(hop.target)
        if restrict is not None:
            rows = restrict(rows, info)
        prop = sa_inspect(hop.model).relationships[hop.relation]
        stmt = _carrying(stmt, rows)
        if prop.secondary is None:
            target = aliased(hop.target, rows.subquery())
            return target, stmt.outerjoin(
                target, getattr(entity, hop.relation).of_type(target)
            )
        # The association table goes inside the scoped rows: joined outside,
        # a link to a hidden row would still add a row of its own.
        link = prop.secondary.alias()
        parents = [
            link.c[secondary.key].label(f"_orm_parent_{index}")
            for index, (_parent, secondary) in enumerate(prop.synchronize_pairs)
        ]
        linked = (
            rows.add_columns(*parents)
            .join(
                link,
                and_(
                    *(
                        column == link.c[secondary.key]
                        for column, secondary in prop.secondary_synchronize_pairs
                    )
                ),
            )
            .subquery()
        )
        target = aliased(hop.target, linked)
        return target, stmt.outerjoin(
            target,
            and_(
                *(
                    linked.c[f"_orm_parent_{index}"] == parent
                    for index, (parent, _secondary) in enumerate(prop.synchronize_pairs)
                )
            ),
        )

    # -- Queryset overrides --------------------------------------------------

    def get_default_queryset(self, model: type, *, limited: bool = True) -> Any:
        from sqlalchemy import select

        stmt = select(model)
        if limited and self._default_query_limit is not None:
            stmt = stmt.limit(self._default_query_limit)
        return stmt

    def is_query_object(self, value: Any) -> bool:
        return isinstance(value, Select)

    def is_model_instance(self, value: Any) -> bool:
        # Where default instrumentation keeps an instance's state; a mapped
        # class has no such key. Custom instrumentation can keep it elsewhere,
        # and a row taken for something else would skip its scope check.
        if "_sa_instance_state" in getattr(value, "__dict__", ()):
            return True
        if isinstance(value, type):
            return False
        return isinstance(sa_inspect(value, raiseerr=False), InstanceState)

    def relation_names(self, model: type) -> set[str]:
        # Called once per field per row while resolving, so the set is cached
        # per model class. Relationships are fixed once mappers configure.
        names = _RELATION_NAMES.get(model)
        if names is None:
            names = set(sa_inspect(model).relationships.keys())
            _RELATION_NAMES[model] = names
        return names

    def _relation_target_model(self, model: type, relation: str) -> type | None:
        from sqlalchemy import inspect as sa_inspect

        try:
            rel = sa_inspect(model).relationships.get(relation)
        except Exception:  # pragma: no cover - defensive
            return None
        return rel.mapper.class_ if rel is not None else None

    def instance_pk(self, instance: Any) -> Any:
        from sqlalchemy import inspect as sa_inspect

        try:
            identity = sa_inspect(instance).identity
        except Exception:  # pragma: no cover - defensive
            return None
        if not identity:
            return None
        return identity[0] if len(identity) == 1 else identity

    def query_model(self, query: Any) -> type | None:
        try:
            return query.column_descriptions[0]["entity"]
        except (AttributeError, IndexError, KeyError, TypeError):
            return None

    def apply_type_scope(
        self, query: Any, model: type | None, info: Any, *, read_as: Any = None
    ) -> Any:
        from sqlalchemy import select

        from strawberry_orm.lazy_resolution import narrowed_from, query_is_scoped

        if model is not None:
            model = _read_entity(model)[0]
        query = _read_as_model(query, model)
        read, alias = _read_entity(self.query_model(query))
        if alias is None or model is not read:
            return super().apply_type_scope(query, model, info, read_as=read_as)
        if query_is_scoped(query):
            return query
        # The scope names the class's own tables, which do not narrow the rows
        # an alias reads; the alias keeps the keys of the rows they narrow to.
        every = select(read)
        scoped = super().apply_type_scope(every, read, info, read_as=read_as)
        if scoped is every:
            return query
        through = [getattr(alias, key.key) for key in _get_sa_pk_columns(read)]
        rows = _kept_keys(scoped)
        return narrowed_from(
            scoped, _carrying(query.where(_whole_key_in(through, rows)), scoped)
        )

    def subclasses_read_as_base(self, model: type) -> list[type]:
        mapper = sa_inspect(model)
        returned = _returned_as_themselves(mapper)
        # A single-table subclass without an identity of its own has no table
        # to be told apart by.
        return [
            sub.class_
            for sub in mapper.self_and_descendants
            if sub is not mapper
            and sub not in returned
            and not sub.single
            and self._holds_rows_of(model, sub.class_)
        ]

    def models_inherited(self, model: type) -> list[type]:
        inherited = []
        for mapper in sa_inspect(model).iterate_to_root():
            inherited.append(mapper.class_)
            # A concrete mapping's table is its own: no base's holds its rows.
            if mapper.concrete:
                break
        return inherited[::-1]

    def governs(self, model: type, row_class: type) -> bool:
        if model is row_class or not super().governs(model, row_class):
            return model is row_class
        # A class mapping no table names none: a scope over it reads the
        # subclass's. One mapping a table names its columns, which a
        # subclass's statement reads only where the subclass shares it.
        if sa_inspect(model, raiseerr=False) is None:
            return True
        return self._holds_rows_of(model, row_class)

    def _holds_rows_of(self, model: type, row_class: type) -> bool:
        """Whether *model*'s table holds every *row_class* row."""
        mapped = sa_inspect(row_class, raiseerr=False) is not None
        return mapped and model in self.models_inherited(row_class)

    def classes_scoped_apart(self, model: type) -> list[type]:
        from sqlalchemy import inspect as sa_inspect

        mapper = sa_inspect(model, raiseerr=False)
        if getattr(mapper, "polymorphic_on", None) is None:
            return []
        # Only a polymorphic load hands back a subclass's row as the subclass.
        returned = set(mapper.polymorphic_map.values())
        return [
            sub.class_
            for sub in mapper.self_and_descendants
            if sub is not mapper
            and sub in returned
            and self._holds_rows_of(model, sub.class_)
            and self._type_querysets.exact(sub.class_) is not None
        ]

    def _scope_subclass_rows(self, query: Any, model: type, info: Any) -> Any:
        """*query* over *model*, less the rows of a subclass its own scope hides.

        Read through *model*, such a row comes back as the subclass and is
        scoped by the subclass's type as well (see ``rows_scoped_apart``).
        Said in the statement, it is left out of counts, aggregates, groups
        and pages as well as the rows. A row of a subclass of it is held to
        both scopes, as each of their tables holds it.
        """
        from sqlalchemy import or_, select

        apart = self.classes_scoped_apart(model)
        if not apart:
            return query
        keys = _get_sa_pk_columns(model)
        conditions = []
        scopes = []
        for cls in apart:
            scoped = self.call_row_scope(
                self._type_querysets.exact(cls), select(cls), info
            )
            scopes.append(scoped)
            conditions.append(
                or_(
                    ~_whole_key_in(keys, _kept_keys(select(cls))),
                    _whole_key_in(keys, _kept_keys(scoped)),
                )
            )
        return _carrying(query.where(*conditions), *scopes)

    def filter_scoped_pks(
        self, model: type, pks: list[Any], info: Any, *, read_as: Any = None
    ) -> Any:
        from sqlalchemy import select

        keys = _get_sa_pk_columns(model)
        scoped = self.apply_type_scope(
            select(model).where(_whole_key_in(keys, pks)), model, info, read_as=read_as
        )
        # Only the keys: as a subquery, the loader options a scope may attach
        # to load what a selection reads are not run for a membership check.
        stmt = _carrying(
            select(*keys).where(_whole_key_in(keys, _kept_keys(scoped))), scoped
        )
        return self._execute_then(
            info,
            stmt,
            lambda result: {
                row[0] if len(row) == 1 else tuple(row) for row in result.all()
            },
        )

    def read_errors(self) -> Any:
        return _database_errors()

    def rows_scope_allows(self, given: Any, scoped: Any) -> Any:
        from sqlalchemy import false
        from sqlalchemy.exc import CompileError

        bounds = ("_limit_clause", "_offset_clause", "_fetch_clause")
        added = [
            name
            for name in bounds
            if getattr(scoped, name, None) is not None
            and getattr(scoped, name) is not getattr(given, name, None)
        ]
        if not added:
            return scoped
        try:
            allows_none = scoped._limit == 0 and "_fetch_clause" not in added
        except CompileError:
            allows_none = False
        if not allows_none:
            raise ValueError(SCOPE_LIMIT_REFUSED)
        return scoped.limit(None).offset(None).where(false())

    def split_parent_predicate(
        self, query: Any, parent_pk: Any
    ) -> tuple[str, Any, Any] | None:
        from sqlalchemy.orm.exc import UnmappedColumnError
        from sqlalchemy.sql import operators
        from sqlalchemy.sql.elements import BinaryExpression

        if query._limit_clause is not None or query._offset_clause is not None:
            return None
        criteria = list(getattr(query, "_where_criteria", ()))
        if not criteria:
            return None

        # The key is read back off each result row, so the predicate must sit on
        # the selected entity's own table; a joined column would group rows by a
        # value that is not the one the join matched.
        try:
            entity = query.column_descriptions[0]["entity"]
            base_table = entity.__table__
        except (AttributeError, IndexError, KeyError):
            return None

        hits = []
        for clause in criteria:
            if not isinstance(clause, BinaryExpression):
                # A BooleanClauseList here means OR / NOT; not rewritable.
                return None
            if clause.operator is not operators.eq:
                continue
            column = clause.left
            bound = getattr(clause.right, "value", None)
            # Require a foreign-key column: a boolean column compared to True
            # would otherwise match a parent whose primary key is 1.
            if not getattr(column, "foreign_keys", None):
                continue
            if getattr(column, "table", None) is not base_table:
                continue
            if bound is not None and bound == parent_pk:
                hits.append((clause, column))

        if len(hits) != 1:
            return None

        hit, column = hits[0]
        # Rows are handed back by the attribute holding the key, which need not
        # be named after its column.
        try:
            attr_name = sa_inspect(entity).get_property_by_column(column).key
        except UnmappedColumnError:
            return None
        remainder = query._clone()
        remainder._where_criteria = tuple(c for c in criteria if c is not hit)
        return attr_name, column, remainder

    def query_signature(self, query: Any) -> str | None:
        from strawberry_orm.lazy_resolution import query_is_scoped

        # A subclass, or an attribute an app set, is copied to every statement
        # derived from this one and can change what it reads, unseen in its SQL.
        if type(query) is not Select or not _set_by_sqlalchemy(query):
            return None
        # Rendering literals inline loses type information, so ``title == 1``
        # and ``title == "1"`` would sign identically even though a strictly
        # typed database treats them differently. Sign the parameterised SQL
        # plus typed bind values instead.
        try:
            compiled = query.compile()
            params = compiled.params
            # Two classes mapped to one table compile alike; the cache key also
            # says which one, and how, the rows are built as.
            cache_key = query._generate_cache_key()
        except Exception:  # pragma: no cover - defensive
            return None
        options = _options_signature(query)
        if options is None or cache_key is None:
            return None
        typed = tuple((key, _signed(params[key])) for key in sorted(params))
        scoped = query_is_scoped(query)
        return repr((str(compiled), typed, options, cache_key.key, scoped))

    def apply_key_filter(
        self, query: Any, attr_name: str, key_handle: Any, keys: list[Any]
    ) -> Any:
        return query.where(key_handle.in_(list(keys)))

    @contextmanager
    def query_probe(self, info: Any) -> Any:
        """Count ORM statements issued on the request session while running."""
        from sqlalchemy import event

        from strawberry_orm.lazy_resolution import QueryProbe

        probe = QueryProbe()
        try:
            session = self._get_session(info)
        except Exception:
            yield probe
            return

        def _on_execute(state: Any) -> None:
            probe.count += 1

        # AsyncSession rejects listeners; they must go on its sync_session.
        target = getattr(session, "sync_session", session)
        event.listen(target, "do_orm_execute", _on_execute)
        try:
            yield probe
        finally:
            event.remove(target, "do_orm_execute", _on_execute)

    def count_query(self, query: Any, info: Any) -> Any:
        from sqlalchemy import func, select

        subq = _unordered(query).subquery()
        counted: Any = subq
        if _may_repeat_rows(query):
            # Rows are read with .unique(), so a join that repeats an entity
            # yields it once; count the distinct entities to match.
            entity = self.query_model(query)
            keys = [
                subq.corresponding_column(c) for c in sa_inspect(entity).primary_key
            ]
            counted = select(*keys).distinct().subquery()
        stmt = _carrying(select(func.count()).select_from(counted), query)
        session = self._get_session(info)
        if self._is_async_session(session):
            return self._scalar_async(session, stmt)
        return self._run_sync(lambda: session.execute(stmt).scalar_one())

    async def _scalar_async(self, session: Any, stmt: Any) -> Any:
        with _database_errors():
            return (await session.execute(stmt)).scalar_one()

    def apply_page(self, query: Any, offset: int, limit: int) -> Any | None:
        from sqlalchemy.exc import CompileError

        if query._fetch_clause is not None:
            return None
        try:
            prior_offset, prior_limit = query._offset or 0, query._limit
        except CompileError:
            # A limit or offset given as an expression cannot be composed.
            return None
        if _may_repeat_rows(query):
            if prior_offset or prior_limit is not None:
                return None
            return _first_appearances_page(query, offset, limit)
        if prior_limit is not None:
            limit = max(0, min(limit, prior_limit - offset))
        missing = _missing_pk(query._order_by_clauses, self.query_model(query))
        if missing:
            query = query.order_by(*missing)
        return query.offset(prior_offset + offset).limit(limit)

    def materialize_query(self, query: Any, info: Any) -> Any:
        return self._execute_stmt(query, info)

    # -- Optimizer -----------------------------------------------------------

    _supports_relation_batching = True
    _supports_windowed_pages = True

    def _make_on_resolver(
        self, model: type, field_name: str, relation: str, return_ann: Any
    ) -> Any:
        return _make_sa_on_resolver(self, model, field_name, relation, return_ann)

    def _make_relation_query_resolver(
        self, model: type, field_name: str, relation: str
    ) -> Any:
        backend = self
        attribute = getattr(model, relation)
        rel_model = self._relation_target_model(model, relation)

        def resolver(self: Any, info: Any) -> Any:
            from strawberry_orm.batching import take_page

            page = take_page(self, field_name, info)
            if page is not None:
                return page
            from sqlalchemy import select
            from sqlalchemy.orm import with_parent

            # The relationship's own join: its key may be another column than
            # the primary key, and its primaryjoin may say more than its keys.
            stmt = select(rel_model).where(with_parent(self, attribute))
            restrict = backend.relation_scope(model, field_name, info, on=relation)
            return stmt if restrict is None else restrict(stmt, info)

        resolver.__name__ = field_name
        return resolver

    def group_counts(self, query: Any, key_field: str, info: Any) -> Any:
        from sqlalchemy import func, select

        subq = _unordered(query).subquery()
        key_col = subq.c[key_field]
        stmt = _carrying(
            select(key_col, func.count()).select_from(subq).group_by(key_col), query
        )
        session = self._get_session(info)
        if self._is_async_session(session):
            return self._group_counts_async(session, stmt)
        return self._run_sync(lambda: dict(session.execute(stmt).all()))

    async def _group_counts_async(self, session: Any, stmt: Any) -> dict[Any, int]:
        with _database_errors():
            return dict((await session.execute(stmt)).all())

    def _relation_connection_spec(
        self, model: type, field_name: str, relation: str
    ) -> Any:
        from sqlalchemy import inspect as sa_inspect

        from strawberry_orm.backends._base import RelationConnectionSpec

        rel = sa_inspect(model).relationships[relation]
        keys = _join_keys(rel)
        # An association table keeps the parent key off the related row, and a
        # join that says more than its keys is not one a key can partition.
        if keys is None or keys[2] is not None:
            return None
        parent_column, related_column, _link = keys
        return RelationConnectionSpec(
            model=model,
            field_name=field_name,
            relation=relation,
            related_model=self._relation_target_model(model, relation),
            key_field=related_column.key,
            parent_key=rel.parent.get_property_by_column(parent_column).key,
        )

    def relation_base_query(self, spec: Any, keys: list[Any], info: Any) -> Any:
        from sqlalchemy import inspect as sa_inspect
        from sqlalchemy import select

        rel = sa_inspect(spec.model).relationships[spec.relation]
        key_column = list(rel.local_remote_pairs)[0][1]
        stmt = select(spec.related_model).where(key_column.in_(keys))
        restrict = self.relation_scope(
            spec.model, spec.field_name, info, on=spec.relation
        )
        return stmt if restrict is None else restrict(stmt, info)

    def optimizer_extension(self, **kwargs: Any) -> type[SchemaExtension]:
        return OptimizerExtension.configure(backend=self, store=self._store)

    def _apply_nested_queryset(
        self,
        stmt: Any,
        parent_entity: type,
        field_name: str,
        related_entity: type,
        info: Any,
    ) -> Any:
        """Re-apply child scoping for nested relation resolvers."""
        get_qs = self._type_querysets.get(related_entity)
        if get_qs is not None:
            stmt = self.call_row_scope(get_qs, stmt, info)

        type_name = self._resolved_type_name(parent_entity, info)
        if type_name:
            hints = self._store.get(type_name, field_name)
            if hints and hints.scope is not None:
                stmt = self.call_row_scope(hints.scope, stmt, info)

        return stmt

    def _plan_relation_loads(
        self, store: Any, entity: type, info: Any, cast: str | None = None
    ) -> tuple[dict[str, _PlannedLoad], list[tuple[type, str, Any]]]:
        """Plan the relations the current selection reads below *entity*.

        Shared by query optimization and by loading relations onto instances
        the caller already holds, so both apply the same row scoping. Returns
        the plan and each relation it loads, with the ``scope=`` its load
        applies, or ``_UNMARKED`` when the load does not apply the scope.
        *cast* is the type the rows are cast to.
        """
        planner = _LoadPlanner(self, store, info)
        return planner.plan(entity, cast), planner.edges

    def _keyed_loads(
        self,
        session: Any,
        rows: list[Any],
        level: dict[str, _PlannedLoad],
        *,
        every: bool = False,
        refill: bool = False,
    ) -> Steps:
        """Read relations by a statement of their own, for every row at once.

        A scoped relation is read as Django's ``Prefetch`` reads it: the
        scope's own statement, narrowed to the rows' keys, then handed to each
        row, and its cache marked with exactly what it was handed. With
        *every*, so is each to-many relation keyed on the related row, which
        then needs no statement re-reading the rows.

        Only rows whose relation is unloaded are filled, unless *refill*: a
        collection the app already holds may carry changes the database has
        not seen. Handing over and marking run on the session's own thread, so
        no other statement on it fills a relation in between.
        """
        from sqlalchemy import select

        for name, load in level.items():
            if not rows:
                return
            if not load.reads_alone(every):
                if _reads_alone_below(load.children):
                    yield from self._keyed_loads(
                        session, _related_rows(rows, name), load.children
                    )
                continue
            missing = (
                list(rows)
                if refill
                else [row for row in rows if name in sa_inspect(row).unloaded]
            )
            local_key, remote, remote_key = load.keys
            keys = [
                key
                for key in dict.fromkeys(getattr(row, local_key) for row in missing)
                if key is not None
            ]
            links = (
                [(key, key) for key in keys]
                if load.link is None
                else (yield from self._linked_keys(session, load.link, keys))
            )
            parents_of: dict[Any, list[Any]] = {}
            for parent, key in links:
                parents_of.setdefault(key, []).append(parent)
            keys = list(parents_of)
            order_by = load.attr.property.order_by
            options = _loader_options(load.children, hold_off=not load.eager)
            children: list[Any] = []
            for start in range(0, len(keys), _KEYS_PER_STATEMENT):
                chunk = keys[start : start + _KEYS_PER_STATEMENT]
                stmt = select(load.mapper.class_).where(remote.in_(chunk))
                if load.scope is not None:
                    stmt = load.scope(stmt)
                if not load.ordered and order_by:
                    stmt = stmt.order_by(*order_by)
                if options:
                    stmt = stmt.options(*options)
                children.extend((yield self._execute_in(session, stmt)))
            grouped: dict[Any, list[Any]] = {}
            for child in children:
                for parent in parents_of.get(getattr(child, remote_key), ()):
                    grouped.setdefault(parent, []).append(child)
            yield self._on_session(
                session,
                _hand_over,
                [(row, grouped.get(getattr(row, local_key), [])) for row in missing],
                name,
                load,
            )
            yield from self._keyed_loads(session, children, load.children)

    def _linked_keys(
        self, session: Any, link: tuple[Any, Any], keys: list[Any]
    ) -> Steps:
        """``(parent key, related key)`` for each row of an association table."""
        from sqlalchemy import select

        parent_link, related_link = link
        links: list[tuple[Any, Any]] = []
        for start in range(0, len(keys), _KEYS_PER_STATEMENT):
            chunk = keys[start : start + _KEYS_PER_STATEMENT]
            stmt = select(parent_link, related_link).where(parent_link.in_(chunk))
            links.extend((yield self._execute_rows_in(session, stmt)))
        return list(dict.fromkeys(links))

    def apply_optimizer_hints(self, store: Any, query: Any, info: Any) -> Any:
        try:
            entity, alias = _read_entity(query.column_descriptions[0]["entity"])
        except (AttributeError, IndexError, KeyError):
            return query

        query = self.apply_type_scope(query, entity, info)
        session = self._get_session(info)
        if alias is not None:
            # Loader options name the class's attributes, which an alias does
            # not take, so the rows it reads are loaded onto once read.
            def read_then_load() -> Steps:
                rows = yield self._execute_in(session, query)
                rows = yield from self._scope_apart(rows, entity, {}, info)
                yield from self._load_relation_steps(store, rows, info)
                return rows

            return _drive(read_then_load())
        plan, _edges = self._plan_relation_loads(store, entity, info)
        options = _loader_options(plan, hold_off=_only_criteria(query))
        loaded = query.options(*options) if options else query

        def steps() -> Steps:
            rows = yield self._execute_in(session, loaded)
            yield from self._keyed_loads(session, rows, plan)
            return (yield from self._scope_apart(rows, entity, plan, info))

        return _drive(steps())

    def _scope_apart(
        self,
        rows: list[Any],
        model: type,
        level: dict[str, _PlannedLoad],
        info: Any,
        read_as: Any = None,
    ) -> Steps:
        """*rows* read under *model*'s scope, less the subclass rows theirs hides.

        A row of a mapped subclass whose type defines its own ``scope_rows``
        is scoped by that as well as by the scope the read ran under. The relations
        *level* loaded onto the rows were read the same way, so each one gives
        up the rows of such a subclass that its scope hides.
        """
        apart = self.rows_scoped_apart(rows, model)
        if apart:
            scoped = self.scope_instances(apart, info, read_as=read_as)
            kept = {id(row) for row in (yield scoped)}
            hidden = {id(row) for row in apart if id(row) not in kept}
            rows = [row for row in rows if id(row) not in hidden]
        for name, load in level.items():
            held = _related_rows(rows, name)
            if not held:
                continue
            # *info* is the field's above: these rows' type is the relation's.
            kept_held = yield from self._scope_apart(
                held, load.mapper.class_, load.children, info, read_as=()
            )
            if len(kept_held) < len(held):
                _keep_only(rows, name, load, {id(row) for row in kept_held})
        return rows

    def load_relations(self, store: Any, instances: list[Any], info: Any) -> list[Any]:
        """Eager-load the selected relations onto instances already in memory.

        Each row is re-selected in its own session, whose identity map hands
        back the very object, so its unloaded relations fill in place. Scalars
        already loaded are left alone, so values fresher than the database
        survive. A relation every row already holds is not read again, unless
        something under it is missing; then only that is read.

        Returns the rows the selection planned loads for, which is empty when
        it named no relations.
        """
        return _drive(self._load_relation_steps(store, instances, info))

    def _load_relation_steps(
        self, store: Any, instances: list[Any], info: Any
    ) -> Steps:
        from sqlalchemy import select
        from sqlalchemy.orm import lazyload

        walks, groups = self._relation_load_groups(store, instances, info)
        planned = [row for rows, _plan in walks for row in rows]
        for session, model, rows, level in groups:
            reread = {
                name: load
                for name, load in level.items()
                if not load.reads_alone(every=True)
            }
            if reread:
                options = _loader_options(reread, hold_off=True) + [
                    lazyload(load.attr)
                    for name, load in level.items()
                    if name not in reread
                ]
                keys = _get_sa_pk_columns(model)
                stmt = select(model).where(
                    _whole_key_in(keys, [_key_value(row, keys) for row in rows])
                )
                copies = yield self._execute_in(session, stmt.options(*options))
                _adopt(rows, copies, keys, reread)
            yield from self._keyed_loads(session, rows, level, every=True)
        for _session, model, rows, level in groups:
            # The rows themselves were checked before anything was loaded.
            yield from self._scope_apart(rows, model, level, info)
        return planned

    def _relation_load_groups(
        self, store: Any, instances: list[Any], info: Any
    ) -> tuple[
        list[tuple[list[Any], dict[str, _PlannedLoad]]],
        list[tuple[Any, type, list[Any], Any]],
    ]:
        """What each session's rows still need loaded.

        Rows are grouped by the session they belong to; only rows in none fall
        back to the request's. Rows cast to different types are planned apart,
        each as its own type. Each group's plan is cut down to the relations
        some row has not loaded, so a group whose rows hold everything already
        costs nothing. Also returns the rows with a plan, each with the whole
        of it.
        """
        fallback: list[Any] = []
        by_session: dict[tuple[int, type, str | None], tuple[Any, list[Any]]] = {}
        for instance in instances:
            session = self._row_session(instance)
            if session is None:
                if not fallback:
                    fallback.append(self._get_session(info))
                session = fallback[0]
            key = (id(session), type(instance), cast_type_name(instance))
            by_session.setdefault(key, (session, []))[1].append(instance)

        walks: list[tuple[list[Any], dict[str, _PlannedLoad]]] = []
        groups: list[tuple[Any, type, list[Any], Any]] = []
        for (_session_id, model, cast), (session, rows) in by_session.items():
            plan, _edges = self._plan_relation_loads(store, model, info, cast)
            if not plan:
                continue
            walks.append((rows, plan))
            for level_model, level_rows, level in _unloaded_levels(model, rows, plan):
                groups.append((session, level_model, level_rows, level))
        return walks, groups

    def _row_session(self, row: Any) -> Any:
        """The session *row* belongs to, as the caller holds it, or ``None``."""
        from sqlalchemy.orm import object_session

        session = object_session(row)
        if session is None:
            return None
        asyncio_module = sys.modules.get("sqlalchemy.ext.asyncio")
        if asyncio_module is None:
            return session
        return asyncio_module.async_object_session(row) or session

    def _on_session(self, session: Any, work: Callable[..., Any], *args: Any) -> Any:
        """Run *work* where *session*'s statements run, as one step.

        An offloaded session runs it on the worker thread, between statements,
        so none of them fills a row it is working on meanwhile.
        """
        if self._is_async_session(session):
            return work(*args)
        return self._run_sync(work, *args)

    # -- Relations a resolver reads itself -----------------------------------

    def _exclusively(self, work: Callable[[], Any]) -> Any:
        """Run *work* where an offloaded session's statements and hand-overs run.

        That is one worker thread, so no other load onto the rows runs meanwhile.
        """
        if self._offload_sync_session:
            return run_orm_work(work)
        return work()

    def relation_loaded(self, row: Any, name: str) -> bool:
        return name not in sa_inspect(row).unloaded

    def relation_holds_scoped(self, row: Any, name: str, token: Any) -> bool:
        from strawberry_orm.lazy_resolution import relation_cache_is_scoped

        return self.relation_loaded(row, name) and relation_cache_is_scoped(
            row, name, scope=token, held=_held
        )

    def held_related(self, rows: list[Any], name: str) -> list[Any]:
        return _related_rows(rows, name)

    def read_relation_scoped(
        self,
        rows: list[Any],
        model: type,
        name: str,
        restrict: Any,
        token: Any,
        info: Any,
    ) -> Any:
        """Read *name* again onto each of *rows* under *restrict*, and mark it.

        What a row held is replaced, unless it holds changes the session has
        not flushed: those are the app's, and could not be told from rows the
        scope hides, so that refuses rather than handing them to a resolver.
        """
        from sqlalchemy import select
        from sqlalchemy.orm import with_parent

        for row in rows:
            state = sa_inspect(row)
            if name not in state.unloaded and state.attrs[name].history.has_changes():
                raise RuntimeError(
                    f"{type(row).__name__}.{name} holds changes not yet flushed, "
                    f"so a resolver reading it through using= cannot be shown "
                    f"only the rows its scope allows. Flush the session first."
                )
        load = _relation_load(model, name)
        load.scope = (
            (lambda stmt: stmt)
            if restrict is None
            else (lambda stmt: restrict(stmt, info))
        )
        load.token = token
        load.eager = not _only_criteria(load.scope(select(load.mapper.class_)))
        by_session: dict[int, tuple[Any, list[Any]]] = {}
        for row in rows:
            session = self._row_session(row) or self._get_session(info)
            by_session.setdefault(id(session), (session, []))[1].append(row)

        def steps() -> Steps:
            for session, held in by_session.values():
                if load.keys is not None:
                    yield from self._keyed_loads(
                        session, held, {name: load}, refill=True
                    )
                    continue
                for row in held:
                    stmt = load.scope(
                        select(load.mapper.class_).where(with_parent(row, load.attr))
                    )
                    found = yield self._execute_in(session, stmt)
                    yield self._on_session(
                        session, _hand_over, [(row, found)], name, load
                    )

        return _drive(steps())

    # -- Helpers -------------------------------------------------------------

    def _get_session(self, info: Any) -> Any:
        if self._session_getter is not None:
            return self._session_getter(info)
        ctx = info.context
        if isinstance(ctx, dict):
            if "session" in ctx:
                s = ctx["session"]
                if callable(s):
                    raise TypeError(
                        "info.context['session'] is callable. "
                        "Use session_getter= on the backend instead."
                    )
                return s
        else:
            if hasattr(ctx, "session"):
                s = ctx.session
                if callable(s):
                    raise TypeError(
                        "info.context.session is callable. "
                        "Use session_getter= on the backend instead."
                    )
                return s
            if hasattr(ctx, "get_session"):
                return ctx.get_session()
        raise RuntimeError(
            "SQLAlchemy backend requires a session_getter or info.context.session"
        )

    def _is_async_session(self, session: Any) -> bool:
        # Importing sqlalchemy.ext.asyncio needs greenlet, which a sync-only
        # app may not have; an AsyncSession exists only once it is imported.
        asyncio_module = sys.modules.get("sqlalchemy.ext.asyncio")
        if asyncio_module is None:
            return False
        return isinstance(session, asyncio_module.AsyncSession)

    def _execute_stmt(self, stmt: Any, info: Any) -> Any:
        return self._execute_in(self._get_session(info), stmt)

    def _execute_in(self, session: Any, stmt: Any) -> Any:
        if self._is_async_session(session):
            return self._execute_stmt_async(session, stmt)
        return self._run_sync(self._execute_stmt_sync, session, stmt)

    def _execute_rows_in(self, session: Any, stmt: Any) -> Any:
        """The rows of a statement over plain columns, as tuples."""

        def read(sync_session: Any) -> list[tuple[Any, ...]]:
            with _database_errors():
                return [tuple(row) for row in sync_session.execute(stmt)]

        if self._is_async_session(session):
            return session.run_sync(read)
        return self._run_sync(read, session)

    def _run_sync(self, work: Callable[..., Any], *args: Any) -> Any:
        """Run *work* on a sync session, off the event loop if asked to.

        Offloaded, every statement runs on one worker thread
        (``thread_sensitive``) and an awaitable comes back, as from an
        ``AsyncSession``. It is opt-in: a pool that keeps a connection per
        thread, as in-memory SQLite's does, would find another database there.
        """
        if self._offload_sync_session:
            return run_orm_work(_sanitizing, work, *args)
        return _sanitizing(work, *args)

    def _execute_stmt_sync(self, session: Any, stmt: Any) -> list[Any]:
        with _database_errors():
            return list(session.execute(stmt).scalars().unique().all())

    async def _execute_stmt_async(self, session: Any, stmt: Any) -> list[Any]:
        with _database_errors():
            result = await session.execute(stmt)
            return list(result.scalars().unique().all())

    def _apply_ref_list_sync(
        self,
        session: Any,
        instance: Any,
        field: str,
        refs: list[Any],
        info: Any,
        authorize: Callable[..., bool] | None,
    ) -> None:
        from strawberry_orm.upserts import run_sync

        writer = self._ref_list_writer(instance, field, refs, info, authorize)
        spec = self._upsert_relation_spec(type(instance), field)
        with (
            _reads_where_writes_go(session, type(instance)),
            _database_errors(WRITE_REFUSED),
            session.begin_nested() as savepoint,
        ):
            writer._ops.write_in(savepoint)
            run_sync(writer.apply_refs(instance, spec, refs))

    async def _apply_ref_list_async(
        self,
        session: Any,
        instance: Any,
        field: str,
        refs: list[Any],
        info: Any,
        *,
        authorize: Callable[..., bool] | None,
    ) -> None:
        from strawberry_orm.upserts import run_async

        writer = self._ref_list_writer(instance, field, refs, info, authorize)
        spec = self._upsert_relation_spec(type(instance), field)
        with (
            _reads_where_writes_go(session, type(instance)),
            _database_errors(WRITE_REFUSED),
        ):
            async with session.begin_nested() as savepoint:
                writer._ops.write_in(savepoint)
                await run_async(writer.apply_refs(instance, spec, refs))


def _changes_unique(instance: Any, names: Iterable[str]) -> bool:
    """Whether saving *instance* writes a column a unique constraint or index covers.

    Such a save is not left for later: an update freeing a value another
    row of the write then takes is written first, as it would be alone.
    """
    state = sa_inspect(instance)
    unique = _unique_attrs(state.mapper)
    if unique is None:
        return True
    named = set(names)
    return any(key in named or state.attrs[key].history.has_changes() for key in unique)


def _unique_attrs(mapper: Any) -> frozenset[str] | None:
    """The attributes of *mapper* on columns a unique constraint or index covers.

    ``None`` when an index covers an expression, which any column may change.
    """
    if mapper in _UNIQUE_ATTRS:
        return _UNIQUE_ATTRS[mapper]
    from sqlalchemy import Column, UniqueConstraint

    columns: set[Any] = set()
    expression = False
    for table in mapper.tables:
        columns.update(column for column in table.columns if column.unique)
        for constraint in table.constraints:
            if isinstance(constraint, UniqueConstraint):
                columns.update(constraint.columns)
        for index in table.indexes:
            if index.unique:
                expression |= not all(isinstance(e, Column) for e in index.expressions)
                columns.update(index.columns)
    unique = None
    if not expression:
        unique = frozenset(
            prop.key
            for prop in mapper.column_attrs
            if any(column in columns for column in prop.columns)
        )
    _UNIQUE_ATTRS[mapper] = unique
    return unique


_UNIQUE_ATTRS: dict[Any, frozenset[str] | None] = {}


class _SQLAlchemyUpsertOps:
    """The calls :class:`~strawberry_orm.upserts.UpsertWriter` makes.

    On an async session, a call that may need I/O returns a coroutine for the
    async driver to await; everything else answers directly.
    """

    def __init__(self, backend: SQLAlchemyBackend, session: Any, info: Any) -> None:
        self._session = session
        self._info = info
        self._async = backend._is_async_session(session)
        self._sync_session = session.sync_session if self._async else session
        #: ``batch_writes``: a row the write updates is flushed with the next
        #: statement the session runs, or as the write ends, not on its own.
        #: Only where the session flushes before it reads, so every read,
        #: the write's lookups and its hooks' queries, sees it.
        self._defer_saves = backend._batch_writes and bool(
            getattr(self._sync_session, "autoflush", False)
        )
        #: The savepoint the write runs in, once it has begun.
        self._savepoint: Any = None

    def write_in(self, savepoint: Any) -> None:
        """Run the write in *savepoint*, the session's or an async session's."""
        self._savepoint = getattr(savepoint, "sync_transaction", savepoint)

    def _refuse_once_rolled_back(self, *rows: Any) -> None:
        """Refuse the write once a flush failing under a hook that caught it rolled it back.

        The session rolls the savepoint back as the flush fails, so a row
        the write went on to add, or change, would be left to the session's
        next flush, outside it. Those of *rows* the write changed are read
        again.
        """
        if self._savepoint is None or self._savepoint.is_active:
            return
        for row in rows:
            state = sa_inspect(row, raiseerr=False)
            if state is not None and state.persistent:
                self._sync_session.expire(row)
        raise ValueError(WRITE_REFUSED)

    # -- Repo-backed reads and writes ----------------------------------------

    def find(self, repo: Any, model: type, query: dict[str, Any]) -> Any:
        if self._async:
            return repo.find_for_upsert_async(model, query, self._info)
        return repo.find_for_upsert(model, query, self._info)

    def get(self, repo: Any, model: type, pk: Any) -> Any:
        if self._async:
            return repo._get_async(model, pk, self._info)
        return repo._get(model, pk, self._info)

    def find_many(self, repo: Any, model: type, lookups: list[dict[str, Any]]) -> Any:
        if self._async:
            return repo.find_many_for_upsert_async(model, lookups, self._info)
        return repo.find_many_for_upsert(model, lookups, self._info)

    def get_many(self, repo: Any, model: type, pks: list[Any]) -> Any:
        if self._async:
            return repo._get_many_async(model, pks, self._info)
        return repo._get_many(model, pks, self._info)

    def holders(self, row: Any, models: list[type]) -> Any:
        """Those of *models*, joined-table subclasses of *row*'s class, holding *row*."""
        from sqlalchemy import select

        identity = sa_inspect(row).identity
        probes = []
        for model in models:
            keys = _get_sa_pk_columns(model)
            matched = (key == value for key, value in zip(keys, identity, strict=True))
            probes.append((model, _kept_keys(select(model).where(*matched)).limit(1)))
        if self._async:
            return self._holders_async(probes)
        return [
            model
            for model, probe in probes
            if self._session.execute(probe).first() is not None
        ]

    async def _holders_async(self, probes: list[tuple[type, Any]]) -> list[type]:
        return [
            model
            for model, probe in probes
            if (await self._session.execute(probe)).first() is not None
        ]

    def create(self, repo: Any, model: type, data: dict[str, Any]) -> Any:
        from strawberry_orm.repo import _overrides

        self._refuse_once_rolled_back()
        if self._refuse_a_held_key(model, data) and not (
            _overrides(repo, "_create") or _overrides(repo, "_create_async")
        ):
            # ``batch_writes``: inserted with the session's next flush.
            instance = model(**data)
            self._sync_session.add(instance)
            return instance
        if self._async:
            return repo._create_async(model, data, self._info)
        return repo._create(model, data, self._info)

    # -- batch_writes --------------------------------------------------------

    def is_pending(self, value: Any) -> bool:
        """Whether *value* is a row ``batch_writes`` has yet to insert."""
        from sqlalchemy.orm.state import InstanceState

        if not self._defer_saves:
            return False
        state = sa_inspect(value, raiseerr=False)
        return isinstance(state, InstanceState) and state.pending

    def flush(self) -> Any:
        """Write what ``batch_writes`` left to the session's next flush."""
        self._refuse_once_rolled_back()
        if not self._defer_saves:
            return None
        return self._session.flush()

    def _refuse_a_held_key(self, model: type, data: dict[str, Any]) -> bool:
        """Refuse a new row taking the key of a row the session holds.

        Its insert fails, after SQLAlchemy warns naming both rows by address:
        a new ``__warningregistry__`` entry for every attempt. Whether the
        row can be left to the session's next flush, with ``batch_writes``:
        only one given no key, which no other new row can take first.
        """
        mapper = sa_inspect(model)
        key = [
            data.get(mapper.get_property_by_column(c).key) for c in mapper.primary_key
        ]
        if None in key:
            return self._defer_saves
        held = self._session.identity_map.get(mapper.identity_key_from_primary_key(key))
        if held is not None and held not in self._session.deleted:
            raise ValueError(WRITE_REFUSED)
        return False

    def save(self, repo: Any, instance: Any, names: Iterable[str]) -> Any:
        """Save *instance*, on which the write set the attributes *names*.

        The unit of work writes only the columns whose value changed, so a
        column set to the value it was read with is flagged, to write it over
        whatever the database holds by then. With ``batch_writes`` a row of
        the write's session is left to its next flush, unless the repo saves
        rows its own way.
        """
        from sqlalchemy.orm.attributes import flag_modified

        from strawberry_orm.repo import _overrides

        self._refuse_once_rolled_back(instance)
        columns = sa_inspect(instance).mapper.column_attrs
        for name in names:
            if name in columns:
                flag_modified(instance, name)
        if (
            self._defer_saves
            and sa_inspect(instance).session is self._sync_session
            and not (_overrides(repo, "_save") or _overrides(repo, "_save_async"))
            and not _changes_unique(instance, names)
        ):
            return None
        if self._async:
            return repo._save_async(instance, self._info)
        return repo._save(instance, self._info)

    def delete(self, repo: Any, instance: Any) -> Any:
        self._refuse_once_rolled_back()
        if self._async:
            return repo._delete_async(instance, self._info)
        return repo._delete(instance, self._info)

    def cascaded(self, row: Any) -> Any:
        """The rows deleting *row* deletes with it.

        Those the ORM's delete cascade reaches, and those a foreign key of a
        table mapped in *row*'s registry, declared ``ondelete="CASCADE"``,
        has the database delete; and theirs, in turn.
        """
        if self._async:
            return self._session.run_sync(_sa_cascaded, row)
        return _sa_cascaded(self._session, row)

    def check_constraints(self) -> Any:
        """Flush, so the database refuses now what it would as the savepoint ends.

        A link is only set on the rows; it is written with the next flush.
        """
        return self._session.flush()

    # -- Relations -----------------------------------------------------------

    def load_attr(self, instance: Any, name: str) -> Any:
        return self._with_loaded(instance, name, lambda value: value)

    def init_collection(self, instance: Any, name: str) -> None:
        """Mark a just-inserted row's collection as loaded and empty."""
        from sqlalchemy.orm.attributes import set_committed_value

        if name in sa_inspect(instance).unloaded:
            set_committed_value(instance, name, [])

    def link(self, parent: Any, spec: Any, child: Any) -> Any:
        self._refuse_once_rolled_back()
        if spec.relation_mode == "reverse_fk":
            if not self._is_child(parent, spec, child):
                for name, value in self.parent_assignment(parent, spec).items():
                    setattr(child, name, value)
            return None

        def append(collection: Any) -> None:
            if child not in collection:
                collection.append(child)

        return self._with_loaded(parent, spec.name, append)

    def unlink(self, parent: Any, spec: Any, child: Any) -> Any:
        self._refuse_once_rolled_back()
        if spec.relation_mode == "reverse_fk":
            for name in self.parent_assignment(parent, spec):
                setattr(child, name, None)
            return None
        return self._with_loaded(
            parent, spec.name, lambda collection: collection.remove(child)
        )

    def drop_link(self, parent: Any, spec: Any, child: Any) -> Any:
        """Delete the join rows linking *child* to *parent*, once *child* is deleted.

        Taking it out of a collection that deletes orphans would delete it,
        soft-deleted or not, and the ORM leaves the link rows of a deleted row
        whose own mapper has no relationship back.
        """
        from sqlalchemy import delete

        state = sa_inspect(child)
        if not (state.deleted or state.was_deleted or child in self._session.deleted):
            return None
        prop = sa_inspect(type(parent)).relationships[spec.name]
        statement = delete(prop.secondary).where(
            *(
                link == getattr(row, mapper.get_property_by_column(column).key)
                for row, mapper, pairs in (
                    (parent, prop.parent, prop.synchronize_pairs),
                    (child, prop.mapper, prop.secondary_synchronize_pairs),
                )
                for column, link in pairs
            )
        )
        if self._async:
            return self._drop_link_async(parent, spec.name, statement)
        self._session.flush()
        self._session.execute(statement)
        self._session.expire(parent, [spec.name])
        return None

    async def _drop_link_async(self, parent: Any, name: str, statement: Any) -> None:
        await self._session.flush()
        await self._session.execute(statement)
        self._session.expire(parent, [name])

    def link_model(self, parent: Any, spec: Any) -> type | None:
        """The class mapped onto relation *spec*'s ``secondary`` table, if any."""
        return _sa_link_class(sa_inspect(type(parent)).relationships[spec.name])

    def link_values(self, parent: Any, spec: Any, child: Any) -> dict[str, Any]:
        """The values of the link row joining *child* to *parent*, by attribute."""
        prop = sa_inspect(type(parent)).relationships[spec.name]
        link = sa_inspect(_sa_link_class(prop))
        return {
            link.get_property_by_column(secondary).key: getattr(
                row, mapper.get_property_by_column(column).key
            )
            for row, mapper, pairs in (
                (parent, prop.parent, prop.synchronize_pairs),
                (child, prop.mapper, prop.secondary_synchronize_pairs),
            )
            for column, secondary in pairs
        }

    def link_rows(self, parent: Any, spec: Any, child: Any) -> Any:
        """The rows of the class mapped onto ``secondary`` joining *child* to *parent*."""
        from sqlalchemy import select

        link = self.link_model(parent, spec)
        statement = select(link).filter_by(**self.link_values(parent, spec, child))
        if self._async:
            return self._all_async(statement)
        return list(self._session.execute(statement).scalars())

    async def _all_async(self, statement: Any) -> list[Any]:
        result = await self._session.execute(statement)
        return list(result.scalars())

    def is_member(self, parent: Any, spec: Any, child: Any) -> Any:
        from sqlalchemy import select
        from sqlalchemy.orm import with_parent

        if spec.relation_mode != "reverse_fk":
            return self._with_loaded(
                parent, spec.name, lambda collection: child in collection
            )
        if not self._is_child(parent, spec, child):
            return False
        # The relationship's primaryjoin may narrow it past the key columns
        # (``Task.done == False``), so ask the database through it.
        model = spec.related_model
        rows = select(model).where(
            with_parent(parent, getattr(type(parent), spec.name)),
            *(
                key == value
                for key, value in zip(
                    _get_sa_pk_columns(model), sa_inspect(child).identity, strict=True
                )
            ),
        )
        statement = select(_kept_keys(rows).exists())
        if self._async:
            return self._scalar_async(statement)
        return self._session.execute(statement).scalar()

    def previous_parent(self, parent: Any, spec: Any, child: Any) -> Any:
        """The other row whose reverse foreign key relation holds *child*, if any."""
        if spec.relation_mode != "reverse_fk" or self._is_child(parent, spec, child):
            return None
        return self.holder(type(parent), spec, child)

    def holder(self, parent_model: type, spec: Any, child: Any) -> Any:
        """The row whose relation *spec*, of *parent_model*, holds *child*.

        Looked for among the rows of the first base of *parent_model* with
        the keys, not *parent_model*'s alone: a base's row holds *child* as
        much as a subclass's, and *child* goes from it all the same.
        """
        from sqlalchemy import select

        keys = {
            parent_key: getattr(child, child_key)
            for parent_key, child_key in self._key_pairs(parent_model, spec)
        }
        if None in keys.values():
            return None
        holding = next(
            mapper.class_
            for mapper in reversed(list(sa_inspect(parent_model).iterate_to_root()))
            if all(mapper.has_property(key) for key in keys)
        )
        statement = select(holding).filter_by(**keys)
        if self._async:
            return self._first_async(statement)
        return self._session.execute(statement).scalars().first()

    async def _first_async(self, statement: Any) -> Any:
        result = await self._session.execute(statement)
        return result.scalars().first()

    async def _scalar_async(self, statement: Any) -> Any:
        result = await self._session.execute(statement)
        return result.scalar()

    def back_reference(
        self, parent_model: type, spec: Any
    ) -> tuple[str | None, str | None]:
        """The attribute and foreign key column a nested child points back with."""
        return spec.remote_attr, self._key_pairs(parent_model, spec)[0][1]

    def parent_scope(self, parent: Any, spec: Any) -> dict[str, Any]:
        if spec.relation_mode != "reverse_fk":
            return {}
        return {
            child_key: getattr(parent, parent_key)
            for parent_key, child_key in self._key_pairs(type(parent), spec)
        }

    def parent_assignment(self, parent: Any, spec: Any) -> dict[str, Any]:
        if spec.relation_mode != "reverse_fk":
            return {}
        if spec.remote_attr is not None:
            return {spec.remote_attr: parent}
        return self.parent_scope(parent, spec)

    # -- Keys ----------------------------------------------------------------

    def pk_value(self, instance: Any) -> Any:
        identity = sa_inspect(instance).identity
        return identity[0] if len(identity) == 1 else identity

    def coerce_pk(self, model: type, value: Any) -> Any:
        from strawberry_orm.repo import _get_sa_pk_column
        from strawberry_orm.upserts import UpsertValidationError

        if len(_get_sa_pk_columns(model)) > 1:
            raise UpsertValidationError(
                "An id cannot name a row keyed by more than one column"
            )
        if not isinstance(value, str):
            return value
        try:
            python_type = _get_sa_pk_column(model).type.python_type
        except NotImplementedError:
            return value
        if python_type is str:
            return value
        try:
            return key_in_range(python_type(value))
        except (TypeError, ValueError):
            raise UpsertValidationError(f"{quoted(value)} is not a valid id") from None

    # -- Internals -----------------------------------------------------------

    def _with_loaded(self, instance: Any, name: str, then: Callable[[Any], Any]) -> Any:
        if self._async and name in sa_inspect(instance).unloaded:
            return self._with_loaded_async(instance, name, then)
        return then(getattr(instance, name))

    async def _with_loaded_async(
        self, instance: Any, name: str, then: Callable[[Any], Any]
    ) -> Any:
        await self._session.refresh(instance, [name])
        return then(getattr(instance, name))

    def _key_pairs(self, parent_model: type, spec: Any) -> list[tuple[str, str]]:
        prop = sa_inspect(parent_model).relationships[spec.name]
        return [
            (
                prop.parent.get_property_by_column(local).key,
                prop.mapper.get_property_by_column(remote).key,
            )
            for local, remote in prop.local_remote_pairs
        ]

    def _is_child(self, parent: Any, spec: Any, child: Any) -> bool:
        return all(
            getattr(child, child_key) == getattr(parent, parent_key)
            for parent_key, child_key in self._key_pairs(type(parent), spec)
        )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _sa_identity(row: Any) -> Any:
    identity = sa_inspect(row).identity
    return identity[0] if len(identity) == 1 else identity


def _sa_cascaded(session: Any, row: Any) -> list[Any]:
    """The persistent rows deleting *row* deletes with it (see ``cascaded``)."""
    seen = {sa_inspect(row).key}
    found: list[Any] = []
    pending = [row]
    while pending:
        current = pending.pop()
        state = sa_inspect(current)
        reached = [obj for obj, *_ in state.mapper.cascade_iterator("delete", state)]
        reached.extend(_sa_deleted_by_keys(session, current))
        reached.extend(_sa_links_deleted(session, current))
        for obj in reached:
            key = sa_inspect(obj).key
            if key is not None and key not in seen:
                seen.add(key)
                found.append(obj)
                pending.append(obj)
    return found


def _sa_deleted_by_keys(session: Any, row: Any) -> list[Any]:
    """The rows whose ``ON DELETE CASCADE`` foreign key points at *row*.

    A class mapping a select, or an abstract concrete base's union, has no
    table, and no keys: its rows are its tables' rows, read by their classes.
    """
    from sqlalchemy import Table, select

    mapper = sa_inspect(type(row))
    tables = set(mapper.tables)
    found: list[Any] = []
    for other in mapper.registry.mappers:
        if not isinstance(other.local_table, Table):
            continue
        for constraint in other.local_table.foreign_key_constraints:
            if constraint.referred_table not in tables:
                continue
            if (constraint.ondelete or "").upper() != "CASCADE":
                continue
            matched = [
                key.parent
                == getattr(row, mapper.get_property_by_column(key.column).key)
                for key in constraint.elements
            ]
            found.extend(
                session.execute(select(other.class_).where(*matched)).scalars()
            )
    return found


def _sa_links_deleted(session: Any, row: Any) -> list[Any]:
    """The link rows of a mapped ``secondary`` the ORM deletes with *row*.

    Deleting a row deletes the rows linking it through its own
    many-to-many relationships, whatever their cascade says.
    """
    from sqlalchemy import select

    found: list[Any] = []
    for prop in sa_inspect(type(row)).relationships:
        link = _sa_link_class(prop)
        if link is None or prop.viewonly:
            continue
        matched = [
            secondary == getattr(row, prop.parent.get_property_by_column(column).key)
            for column, secondary in prop.synchronize_pairs
        ]
        found.extend(session.execute(select(link).where(*matched)).scalars())
    return found


def _sa_link_class(prop: Any) -> type | None:
    """The class mapped onto relationship *prop*'s ``secondary`` table, if any."""
    if prop.secondary is None:
        return None
    for mapper in prop.parent.registry.mappers:
        inherited = mapper.inherits is not None and (
            mapper.inherits.local_table is prop.secondary
        )
        if mapper.local_table is prop.secondary and not inherited:
            return mapper.class_
    return None


def _links_to_nothing(instance: Any, parent_model: type, fname: str) -> bool:
    """Whether *instance* holds to-one *fname*'s foreign key as ``NULL``.

    No row can match it: a statement would compare the related key with
    ``NULL``, which finds nothing and which SQLAlchemy warns about. A key that
    is not loaded is not known, and while the session has changes to flush,
    the statement's autoflush may still set it, so neither is trusted.
    """
    from sqlalchemy.orm import MANYTOONE

    rel = sa_inspect(parent_model).relationships[fname]
    keys = _join_keys(rel)
    if rel.direction is not MANYTOONE or keys is None:
        return False
    state = sa_inspect(instance)
    session = state.session
    pending = session is not None and (session.new or session.dirty or session.deleted)
    if pending and session.autoflush:
        return False
    key = state.mapper.get_property_by_column(keys[0]).key
    return key in state.dict and state.dict[key] is None


def _scoped_sa_relation(
    backend: Any,
    instance: Any,
    parent_model: type,
    fname: str,
    rel_model: type,
    info: Any,
    *,
    uselist: bool = True,
) -> Any:
    """Return the related rows for *fname*, with row scoping applied.

    The optimizer scopes relations when it builds the eager load, but a
    resolver that returns materialized rows never gives it a statement to work
    on. Reading the attribute would then emit an unscoped lazy SELECT and hand
    back rows the caller may not read, so the scope is applied here instead.

    A cache is returned only when this library filled it after applying
    ``scope_rows``. A ``joinedload`` in the resolver is re-queried.
    """
    from inspect import isawaitable

    from sqlalchemy import select
    from sqlalchemy.orm import with_parent

    from strawberry_orm.lazy_resolution import (
        _sqlalchemy_relation_prefetched,
        relation_cache_is_scoped,
    )

    restrict = backend.relation_scope(parent_model, fname, info)
    if restrict is None:
        if fname in sa_inspect(instance).unloaded:
            session = backend._row_session(instance)
            if backend._is_async_session(session):
                # Loading it is I/O, which an AsyncSession allows only through
                # its greenlet bridge: read plainly, it raises MissingGreenlet.
                return session.run_sync(lambda _sync: getattr(instance, fname))
        return getattr(instance, fname)
    # Checked and returned as one value: an offloaded load can replace it.
    held = _held(instance, fname)
    if _sqlalchemy_relation_prefetched(instance, fname) and relation_cache_is_scoped(
        instance,
        fname,
        scope=backend._field_scope(parent_model, fname, info),
        held=lambda _row, _name: held,
    ):
        return held
    if _links_to_nothing(instance, parent_model, fname):
        return [] if uselist else None

    stmt = select(rel_model).where(with_parent(instance, getattr(parent_model, fname)))
    rows = backend._execute_stmt(restrict(stmt, info), info)
    if uselist:
        return rows
    if isawaitable(rows):

        async def _await_first() -> Any:
            found = await rows
            return found[0] if found else None

        return _await_first()
    return rows[0] if rows else None


def _make_sa_on_resolver(
    backend: Any, parent_model: type, field_name: str, relation: str, return_ann: Any
) -> Any:
    """Serve a ``on=`` field on SQLAlchemy.

    Loader options populate the mapped attribute, so there is nowhere to put a
    second view of the same relation. The statement is therefore built per
    parent and left for the batcher to collapse, which is why one of these
    cannot be declared with batching turned off.

    The statement is the relation's join rebuilt from its keys, so only a
    to-many relation joining on the parent's primary key alone is served: any
    other would list rows the relation does not, or cost a query per parent.
    """
    from sqlalchemy import inspect as sa_inspect

    mapper = sa_inspect(parent_model)
    rel = mapper.relationships[relation]
    view = f"{parent_model.__name__}.{field_name}: on={relation!r}"
    if rel.secondary is not None:
        raise ValueError(
            f"{view} goes through an association table, so the rows carry no "
            f"column tying them to one parent and the batcher cannot collapse "
            f"the per-parent queries. The field would cost a query per parent "
            f"row; write it as orm.field.lazy instead."
        )
    keys = _join_keys(rel)
    if keys is None:
        raise ValueError(
            f"{view} joins on more than one column, or its primaryjoin says more "
            f"than the key comparison, so a query built from its key would list "
            f"rows the relation does not. Write it as orm.field.lazy instead."
        )
    if not rel.uselist:
        raise ValueError(
            f"{view} is a to-one relation, and the batcher collapses only lists "
            f"keyed on the parent, so the field would cost a query per parent "
            f"row; write it as orm.field.lazy instead."
        )
    parent_column, related_column, _link = keys
    parent_key = mapper.get_property_by_column(parent_column).key
    if _get_sa_pk_names(parent_model) != {parent_key}:
        raise ValueError(
            f"{view} joins on {parent_model.__name__}.{parent_key} rather than "
            f"on {parent_model.__name__}'s primary key alone, and the batcher "
            f"collapses the per-parent queries by primary key. The field would "
            f"cost a query per parent row; write it as orm.field.lazy instead."
        )

    # The batcher collapses these by rewriting ``fk = <pk>`` into
    # ``fk IN (...)``, and only recognises that predicate with the column on
    # the left. with_parent() emits it the other way round, which reads
    # identically in SQL but silently costs a query per parent.
    rel_model = backend._relation_target_model(parent_model, relation)

    def resolver(self: Any, info: Any) -> Any:
        from sqlalchemy import select

        stmt = select(rel_model).where(related_column == getattr(self, parent_key))
        restrict = backend.relation_scope(parent_model, field_name, info, on=relation)
        return stmt if restrict is None else restrict(stmt, info)

    resolver.__name__ = field_name
    resolver.__annotations__ = {
        "info": strawberry.types.Info,
        "return": return_ann,
    }
    return resolver


def _make_sa_plain_rel_resolver(
    backend: Any,
    fname: str,
    parent_model: type,
    rel_model: type,
    return_ann: Any,
    *,
    uselist: bool = True,
) -> Any:
    """Create a field for a relation that takes no generated arguments."""

    def resolver(self: Any, info: Any) -> Any:
        return _scoped_sa_relation(
            backend, self, parent_model, fname, rel_model, info, uselist=uselist
        )

    resolver.__name__ = fname
    resolver.__annotations__ = {
        "info": strawberry.types.Info,
        "return": return_ann,
    }
    return strawberry.field(resolver=reads_relation(resolver, fname))


def _make_sa_rel_resolver(
    backend: Any,
    fname: str,
    parent_model: type,
    rel_model: type,
    filter_type: Any,
    order_type: Any,
) -> Any:
    """Create a Strawberry field for an SA relationship with filter/order.

    When no filter/order is provided by the caller, falls back to the
    eagerly-loaded attribute.  Otherwise issues a fresh query on
    ``with_parent`` so the database handles the filtering/ordering.
    """
    info_type = strawberry.types.Info

    def _build_stmt(self: Any, info: Any) -> Any:
        from sqlalchemy import select
        from sqlalchemy.orm import with_parent

        stmt = select(rel_model).where(with_parent(self, getattr(parent_model, fname)))
        return backend._apply_nested_queryset(
            stmt,
            parent_model,
            fname,
            rel_model,
            info,
        )

    def _execute(stmt: Any, info: Any) -> Any:
        return backend._execute_stmt(stmt, info)

    if filter_type and order_type:

        def resolver(
            self: Any, info: Any, filter: Any = None, order: Any = None
        ) -> Any:
            if filter is None and order is None:
                return _scoped_sa_relation(
                    backend, self, parent_model, fname, rel_model, info
                )
            stmt = _build_stmt(self, info)
            if filter is not None:
                stmt = backend.apply_filters(stmt, filter, rel_model, info=info)
            if order is not None:
                stmt = backend.apply_ordering(stmt, order, rel_model, info=info)
            return _execute(stmt, info)

        resolver.__annotations__ = {
            "info": info_type,
            "filter": filter_type | None,
            "order": list[order_type] | None,
        }
    elif filter_type:

        def resolver(self: Any, info: Any, filter: Any = None) -> Any:
            if filter is None:
                return _scoped_sa_relation(
                    backend, self, parent_model, fname, rel_model, info
                )
            stmt = _build_stmt(self, info)
            stmt = backend.apply_filters(stmt, filter, rel_model, info=info)
            return _execute(stmt, info)

        resolver.__annotations__ = {
            "info": info_type,
            "filter": filter_type | None,
        }
    else:

        def resolver(self: Any, info: Any, order: Any = None) -> Any:
            if order is None:
                return _scoped_sa_relation(
                    backend, self, parent_model, fname, rel_model, info
                )
            stmt = _build_stmt(self, info)
            stmt = backend.apply_ordering(stmt, order, rel_model, info=info)
            return _execute(stmt, info)

        resolver.__annotations__ = {
            "info": info_type,
            "order": list[order_type] | None,
        }

    return strawberry.field(resolver=reads_relation(resolver, fname))


_SA_TYPE_MAP: dict[str, type] = {
    "INTEGER": int,
    "SMALLINT": int,
    "BIGINT": int,
    "FLOAT": float,
    "NUMERIC": Decimal,
    "DECIMAL": Decimal,
    "VARCHAR": str,
    "CHAR": str,
    "TEXT": str,
    "BOOLEAN": bool,
    "DATE": datetime.date,
    "TIME": datetime.time,
    "DATETIME": datetime.datetime,
    "TIMESTAMP": datetime.datetime,
    "UUID": str,
    "JSON": str,
    "BLOB": bytes,
}


def _sa_python_type(column_type: Any) -> type:
    """The Python type a column of *column_type* shows as.

    A type is looked up by its class and each class it derives from, so the
    generic ``SmallInteger`` and ``BigInteger`` read as ``Integer`` does. A
    type that wraps another (``impl``) is read as the type it wraps.
    """
    for candidate in (getattr(column_type, "impl", None), column_type):
        for cls in type(candidate).__mro__:
            found = _SA_TYPE_MAP.get(cls.__name__.upper())
            if found is not None:
                return found
    return str


def _sa_needs_value(column: Any) -> bool:
    """Whether an INSERT that leaves *column* out is refused by the database."""
    return (
        # A column_property can be an expression, which no INSERT writes.
        isinstance(column, Column)
        and not column.nullable
        and column.default is None
        # Also set for a computed, an identity and a trigger-filled column.
        and column.server_default is None
        and getattr(column.table, "autoincrement_column", None) is not column
    )


def _get_sa_pk_names(model: type) -> set[str]:
    """Return the set of primary-key column attribute names for an SA model."""
    from sqlalchemy import inspect as sa_inspect

    mapper = sa_inspect(model)
    return {mapper.get_property_by_column(col).key for col in mapper.primary_key}


def _read_entity(entity: Any) -> tuple[Any, Any]:
    """The mapped class *entity* reads, and *entity* itself if it is an alias:
    ``aliased()`` or ``with_polymorphic()``."""
    from sqlalchemy import inspect as sa_inspect

    found = sa_inspect(entity, raiseerr=False)
    if not getattr(found, "is_aliased_class", False):
        return entity, None
    return found.mapper.class_, entity


def _reads_own_tables(found: Any) -> bool:
    """Whether *found*, an entity's inspection, reads its class's tables under
    their own names: the class does, and so does a ``with_polymorphic()`` that
    is not aliased."""
    from sqlalchemy import Table
    from sqlalchemy.sql.selectable import FromGrouping, Join
    from sqlalchemy.sql.util import surface_selectables

    if not found.is_aliased_class:
        return True
    return all(
        isinstance(part, (Table, Join, FromGrouping))
        for part in surface_selectables(found.selectable)
    )


def _read_as_model(query: Any, model: Any) -> Any:
    """*query*, a select of rows, as a select over their class's own tables.

    The scope, a client's filters and orders, groups and aggregates are written
    over those tables. Read under another name - through ``aliased()``, a
    subquery or CTE read as the class, or an aliased ``with_polymorphic()`` -
    or not read at all, by a select of a base of *model*, a clause written over
    them reads a copy joined to nothing, and holds for every row as soon as one
    row of the table meets it, one the scope hides as much as any. The rows
    are kept by key instead, in the order *query* gives them and under its
    limit and offset, so those clauses go on as on a select of the class.
    """
    from sqlalchemy import func, select
    from sqlalchemy.orm import Mapper, with_polymorphic

    from strawberry_orm.lazy_resolution import narrowed_from

    entity = (
        query.column_descriptions[0].get("entity")
        if query.column_descriptions
        else None
    )
    found = sa_inspect(entity, raiseerr=False)
    mapper = getattr(found, "mapper", None)
    if mapper is None:
        return query
    target = mapper
    wanted = sa_inspect(model, raiseerr=False)
    if isinstance(wanted, Mapper) and not mapper.isa(wanted):
        if not wanted.isa(mapper):
            raise TypeError(
                f"A select of {mapper.class_.__name__} cannot be read as "
                f"{wanted.class_.__name__}: neither inherits from the other."
            )
        target = wanted
    if target is mapper and _reads_own_tables(found):
        return query
    read = target.class_
    if target is mapper:
        subclasses = [
            m.class_ for m in found.with_polymorphic_mappers if m is not mapper
        ]
        if subclasses:
            read = with_polymorphic(read, subclasses)
    keys = _get_sa_pk_columns(target.class_)
    inner = query.limit(None).offset(None)
    order = inner._order_by_clauses
    stmt = select(read).where(_whole_key_in(keys, _kept_keys(_unordered(inner))))
    if order:
        numbered = (
            _kept_keys(_unordered(inner))
            .add_columns(func.row_number().over(order_by=order).label("_orm_row"))
            .subquery()
        )
        held = list(numbered.c)[:-1]
        position = (
            select(numbered.c._orm_row)
            .where(*(column == key for column, key in zip(held, keys, strict=True)))
            .scalar_subquery()
        )
        stmt = stmt.order_by(position)
    stmt = stmt.limit(query._limit_clause).offset(query._offset_clause)
    stmt = _carrying(stmt, query).execution_options(**query.get_execution_options())
    return narrowed_from(query, stmt)


def _returned_as_themselves(mapper: Any) -> set[Any]:
    """The mappers whose rows a read of *mapper* hands back as their own class."""
    if mapper.polymorphic_on is None:
        return set()
    return set(mapper.polymorphic_map.values())


def _get_sa_pk_columns(model: type) -> list[Any]:
    """Every primary-key column attribute of *model*, in key order."""
    from sqlalchemy import inspect as sa_inspect

    mapper = sa_inspect(model)
    return [
        mapper.get_property_by_column(column).class_attribute
        for column in mapper.primary_key
    ]


def _whole_key_in(keys: list[Any], rows: Any) -> Any:
    """Whether a row's *keys* are among *rows*.

    *rows* is a select of the same columns, or a list of rows' values of them
    as :func:`_key_value` reads them. A key of more than one column is
    compared as one value: matching on its first column alone takes in every
    row that shares it.
    """
    from sqlalchemy import tuple_

    if len(keys) == 1:
        return keys[0].in_(rows)
    return tuple_(*keys).in_(rows)


def _key_value(row: Any, keys: list[Any]) -> Any:
    """*row*'s value of *keys*: a tuple of them, for a key of several columns."""
    values = tuple(getattr(row, key.key) for key in keys)
    return values[0] if len(values) == 1 else values


def _kept_keys(rows: Any) -> Any:
    """*rows*, a select of an entity, cut down to the keys of the rows it keeps.

    The keys are read off the entity *rows* selects, the class or an alias of
    it, so the select still reads every table its criteria name. A joined
    subclass's key columns, and the key attribute it can inherit, are its
    base's, which alone read only the base's table: a criterion on the
    subclass's own would then hold for the whole key set as soon as any one of
    its rows met it. Kept from correlating, the set is the same inside a
    statement over those tables.
    """
    entity = rows.column_descriptions[0]["entity"]
    keys = _get_sa_pk_columns(_read_entity(entity)[0])
    return rows.with_only_columns(
        *(getattr(entity, key.key) for key in keys)
    ).correlate(None)


def _options_signature(query: Any) -> tuple[Any, ...] | None:
    """What *query*'s loader and execution options say, to compare it by.

    Neither is in the compiled SQL: a loader option shapes the loads that
    follow, and a ``do_orm_execute`` hook can read either to change what the
    statement reads. A loader option is compared by its cache key and the
    values it binds; ``None`` for one without a cache key, such as a
    ``UserDefinedOption``, which leaves nothing to compare it by.
    """
    loaders = []
    for option in query._with_options:
        generate = getattr(option, "_generate_cache_key", None)
        key = generate() if generate is not None else None
        if key is None:
            return None
        bound = tuple(_signed(bind.effective_value) for bind in key.bindparams)
        loaders.append((key.key, bound))
    execution = tuple(
        (name, _signed(value))
        for name, value in sorted(query.get_execution_options().items())
    )
    return tuple(loaders), execution


def _signed(value: Any) -> Any:
    """*value* as a signature compares it: plain data by type and value.

    Anything else is compared by identity, which the statement holding it
    keeps from being reused while siblings are compared.
    """
    if isinstance(value, dict):
        return "dict", tuple(
            sorted(((_signed(k), _signed(v)) for k, v in value.items()), key=repr)
        )
    signed = signed_value(value)
    return ("object", id(value)) if signed is None else signed


def _set_by_sqlalchemy(statement: Any) -> bool:
    """True when every attribute of *statement* is one ``Select`` declares, or
    the library's mark that its type's scope is applied."""
    from strawberry_orm.lazy_resolution import _QUERY_SCOPED

    return all(
        name in ("_raw_columns", _QUERY_SCOPED) or hasattr(Select, name)
        for name in vars(statement)
    )


def _missing_pk(order_clauses: Any, entity: Any) -> list[Any]:
    """The primary-key columns an order lacks, to end it with.

    Each page is cut by its own query, and a database breaks ties in a
    non-unique order however it likes, differently from one page to the next,
    so a row could land on two pages and another on none. The key is read
    off *entity* itself, so an aliased entity is ordered by its own columns.
    """
    from sqlalchemy.sql import coercions, roles
    from sqlalchemy.sql.util import unwrap_order_by

    mapper = getattr(sa_inspect(entity, raiseerr=False), "mapper", None)
    if mapper is None:
        return []
    ordered = [
        column
        for clause in order_clauses
        for column in unwrap_order_by(coercions.expect(roles.OrderByRole, clause))
    ]
    primary_key = [
        getattr(entity, mapper.get_property_by_column(column).key).expression
        for column in mapper.primary_key
    ]
    return [
        pk
        for pk in primary_key
        if not any(
            pk.shares_lineage(column) and getattr(column, "table", None) is pk.table
            for column in ordered
        )
    ]


#: What a client is told when a statement run by a read fails.
_READ_REFUSED = "Invalid filter expression"


def _sanitized(exc: Any, refused: str = _READ_REFUSED) -> Exception:
    """What a client sees in place of a database error.

    The original names tables and columns, or the database host, and a
    write's carries the row's values, so it is kept only as the cause, for the
    server log. Only an error from running the statement is the request's
    doing: a refused connection ("too many clients") carries no statement, and
    a dropped one is invalidated.
    """
    if exc.statement is None or getattr(exc, "connection_invalidated", False):
        return ConnectionError("Database connection failed")
    return ValueError(refused)


#: Why a write is refused on a session reading apart from where it writes.
_READS_APART = (
    "This session reads rows from another database than it writes them to, "
    "so a write would decide on rows as they were. Send its reads where it "
    "writes while strawberry_orm.is_writing() is true"
)


@contextmanager
def _reads_where_writes_go(session: Any, model: type) -> Generator[None]:
    """Run a write of *model* on *session*, unless it would read elsewhere.

    An app routes its reads in its session's ``get_bind()``. A write decides
    on what it reads of any model - its rows, its repos' scopes, its hooks'
    own queries - so every model of *model*'s registry the session binds is
    asked where it is read, and where it is written, while the write runs.
    """
    from sqlalchemy import Table, select, update
    from sqlalchemy.exc import UnboundExecutionError

    sync_session = getattr(session, "sync_session", session)
    mappers = sorted(
        sa_inspect(model).registry.mappers,
        key=lambda mapper: mapper.class_ is not model,
    )
    with writing():
        for mapper in mappers:
            table = mapper.local_table
            if not isinstance(table, Table):
                continue
            try:
                reads = sync_session.get_bind(mapper, clause=select(mapper))
                writes = sync_session.get_bind(mapper, clause=update(table))
            except UnboundExecutionError:
                continue
            if reads is not writes:
                raise TypeError(_READS_APART) from LookupError(
                    f"{mapper.class_.__qualname__} is read from another "
                    f"database than it is written to"
                )
        yield


@contextmanager
def _database_errors(refused: str = _READ_REFUSED) -> Generator[None]:
    """Raise what a client may see in place of an error running a statement.

    ``StatementError`` covers the driver's errors and SQLAlchemy's own, such
    as a value the column's type cannot bind; each carries the statement.
    A statement SQLAlchemy cannot compile raises before it has one, with a
    message that describes the statement all the same, and so does a flush
    that cannot write the rows as they were left (``StaleDataError``, or an
    ``AssertionError`` blanking out a key column). The driver raises
    ``OverflowError`` for an integer its column type cannot hold, and its own
    errors as they are to code using its connection directly; and one error
    of any type as it binds a value (``UnicodeEncodeError`` for a lone
    surrogate), which SQLAlchemy passes on as it is.
    """
    from sqlalchemy.exc import SQLAlchemyError, StatementError
    from sqlalchemy.exc import TimeoutError as PoolTimeoutError

    try:
        yield
    except StatementError as exc:
        raise _sanitized(exc, refused) from exc
    except PoolTimeoutError as exc:
        raise ConnectionError("Database connection failed") from exc
    except (SQLAlchemyError, OverflowError, *driver_errors()) as exc:
        raise ValueError(refused) from exc
    except Exception as exc:
        if not raised_by_orm(exc, ("sqlalchemy.",), _STATEMENT_MODULES):
            raise
        raise ValueError(refused) from exc


#: Where SQLAlchemy compiles and runs a statement.
_STATEMENT_MODULES = ("sqlalchemy.engine.", "sqlalchemy.sql.", "sqlalchemy.dialects.")


def _sanitizing(work: Callable[..., Any], *args: Any) -> Any:
    with _database_errors():
        return work(*args)


def _first_appearances_page(query: Any, offset: int, limit: int) -> Any | None:
    """A page of the entities a join to many rows repeats, cut by the database.

    Rows are read with ``.unique()``, which keeps each entity where its first
    row is. Each entity is numbered by that row, so the page counts entities,
    not the rows the join makes of them. ``None`` for a statement whose
    entities cannot be numbered this way: one with a second FROM or more than
    one entity.

    The criteria of a ``with_loader_criteria`` go on the page's statement,
    where SQLAlchemy applies them to the numbered rows too. Other loader
    options may lean on the join (``contains_eager``), so with one the page is
    *query* itself, narrowed to the entities numbered onto the page, each read
    with the rows the join makes of it.
    """
    from sqlalchemy import and_, func, select

    from strawberry_orm.lazy_resolution import narrowed_from

    entity = query.column_descriptions[0]["entity"]
    mapper = getattr(sa_inspect(entity, raiseerr=False), "mapper", None)
    if (
        mapper is None
        or len(query.column_descriptions) != 1
        or len(query.get_final_froms()) != 1
    ):
        return None
    keys = [
        getattr(entity, mapper.get_property_by_column(column).key)
        for column in mapper.primary_key
    ]
    order = [*query._order_by_clauses, *_missing_pk(query._order_by_clauses, entity)]
    labels = [f"_orm_key{i}" for i in range(len(keys))]
    numbered = (
        query.with_only_columns(
            *(key.label(label) for key, label in zip(keys, labels, strict=True)),
            func.row_number().over(order_by=order).label("_orm_row"),
        )
        .order_by(None)
        .subquery()
    )
    firsts = (
        select(
            *(numbered.c[label] for label in labels),
            func.min(numbered.c._orm_row).label("_orm_first"),
        )
        .group_by(*(numbered.c[label] for label in labels))
        .subquery()
    )
    if not _only_criteria(query):
        on_page = (
            select(*(firsts.c[label] for label in labels))
            .order_by(firsts.c._orm_first)
            .offset(offset)
            .limit(limit)
        )
        page = query.where(_whole_key_in(keys, on_page)).order_by(
            *_missing_pk(query._order_by_clauses, entity)
        )
    else:
        page = _carrying(
            select(entity)
            .join(
                firsts,
                and_(
                    *(
                        key == firsts.c[label]
                        for key, label in zip(keys, labels, strict=True)
                    )
                ),
            )
            .order_by(firsts.c._orm_first)
            .offset(offset)
            .limit(limit),
            query,
        )
    return narrowed_from(query, page)


def _may_repeat_rows(stmt: Any) -> bool:
    """True when *stmt* can return one entity on several rows.

    That happens through a join to many rows, a join the ORM cannot see the
    shape of, or a second FROM. A join along a many-to-one relationship
    cannot repeat the row, and neither can a ``DISTINCT`` statement.
    """
    if stmt._distinct:
        return False
    if len(stmt.column_descriptions) != 1 or len(stmt.get_final_froms()) != 1:
        return True
    for target, *_rest in stmt._setup_joins:
        prop = getattr(target, "property", None)
        if getattr(prop, "uselist", True):
            return True
    return False


def _introspect_sa_model(
    model: type,
) -> list[tuple[str, type, bool, type | None]]:
    """Return (field_name, python_type, is_relation, related_model) for each
    column and relationship on an SQLAlchemy mapped class."""
    from sqlalchemy import inspect as sa_inspect

    mapper = sa_inspect(model)
    result: list[tuple[str, type, bool, type | None]] = []

    # Named by the attribute, which is what the inputs read through: the
    # database's column name can belong to another attribute, such as a
    # hybrid masking the column it is named after.
    for prop in mapper.column_attrs:
        col = prop.columns[0]
        py_type = _sa_python_type(col.type)

        fk_target = None
        if col.foreign_keys:
            fk = next(iter(col.foreign_keys))
            target_table = fk.column.table if fk.column is not None else None
            if target_table is not None:
                for rel_mapper in mapper.registry.mappers:
                    if rel_mapper.local_table is target_table:
                        fk_target = rel_mapper.class_
                        break

        result.append((prop.key, py_type, False, fk_target))

    for rel in mapper.relationships:
        target_model = rel.mapper.class_
        result.append((rel.key, Any, True, target_model))

    return result


# ---------------------------------------------------------------------------
# Filter translation
# ---------------------------------------------------------------------------

_LOOKUP_TO_SA_OP: dict[str, str] = {
    "exact": "__eq__",
    "neq": "__ne__",
    "gt": "__gt__",
    "gte": "__ge__",
    "lt": "__lt__",
    "lte": "__le__",
    "contains": "contains",
    "i_contains": "icontains",
    "starts_with": "startswith",
    "i_starts_with": "istartswith",
    "ends_with": "endswith",
    "i_ends_with": "iendswith",
}


def _sa_relation_scope_criteria(
    backend: Any,
    model: type,
    relation: str,
    info: Any,
    query: Any = None,
    *,
    aliased: bool = False,
) -> tuple[Any | None, Any]:
    """Criteria limiting *relation* to the rows its type's scope allows.

    A scope that only filters the related table's own columns is applied as
    its WHERE clause. Any other is embedded whole as a subquery over primary
    keys, so joins, limits and anything else ``scope_rows`` adds are carried
    across intact, and *query*, the statement the criteria go in, comes back
    carrying its ``with_loader_criteria``. Any ``scope=`` on this edge is
    applied too, so a filter cannot reach rows the read path hides.

    *aliased* says the criteria will be read off an alias of the related
    table. The subquery then keeps reading the table itself, which is what a
    ``with_loader_criteria`` it carries applies to.
    """
    if backend is None:
        return None, query
    get_qs = backend.relation_scope(model, relation, info)
    if get_qs is None:
        return None, query

    from sqlalchemy import select as sa_select

    related = backend._relation_target_model(model, relation)
    scoped = get_qs(sa_select(related), info)
    lifted = _liftable_criteria(scoped, related, model)
    if lifted is not None:
        return lifted, query
    kept = _kept_keys(scoped)
    if aliased:
        kept = kept._annotate(_AS_WRITTEN)
    return (
        _whole_key_in(_get_sa_pk_columns(related), kept),
        _carrying(query, scoped),
    )


def _unordered(query: Any) -> Any:
    """*query* without its ORDER BY, when the order cannot change which rows it has.

    It can with a limit, and with PostgreSQL's ``DISTINCT ON``, which keeps the
    first row of each group in that order.
    """
    if (
        query._limit_clause is not None
        or query._offset_clause is not None
        or query._fetch_clause is not None
        or query._distinct_on
    ):
        return query
    return query.order_by(None)


def _carrying(outer: Any, *embedded: Any) -> Any:
    """*outer* with the ``with_loader_criteria`` of statements embedded in it.

    SQLAlchemy applies those criteria from the outermost statement only, to
    every place their entity is read in it, so the rows a scope keeps through
    them are lost once the scope runs inside another statement.
    """
    from sqlalchemy.orm.util import LoaderCriteriaOption

    held = {id(option) for option in getattr(outer, "_with_options", ())}
    carried = []
    for stmt in embedded:
        for option in getattr(stmt, "_with_options", ()):
            if isinstance(option, LoaderCriteriaOption) and id(option) not in held:
                held.add(id(option))
                carried.append(option)
    return outer.options(*carried) if carried else outer


def _only_criteria(stmt: Any) -> bool:
    """Whether *stmt*'s options are only ``with_loader_criteria``, which load nothing."""
    from sqlalchemy.orm.util import LoaderCriteriaOption

    return all(
        isinstance(option, LoaderCriteriaOption)
        for option in getattr(stmt, "_with_options", ())
    )


def _liftable_criteria(scoped: Any, related: type, model: type) -> Any | None:
    """The scope's WHERE clause, when it can stand in for the whole statement.

    Inside a correlated EXISTS, ``pk IN (SELECT pk ... WHERE scope)`` is
    re-evaluated for every outer row on SQLite. A scope that only filters the
    related table's own columns means the same thing as its WHERE clause, so
    that is used instead. Anything more - joins, limits, grouping, nested
    selects, raw SQL, a relation back to the same table, or criteria the WHERE
    clause does not hold - keeps the subquery.
    """
    from sqlalchemy import inspect as sa_inspect

    mapper = sa_inspect(related)
    if (
        mapper.local_table is sa_inspect(model).local_table
        # The discriminator of a class sharing its table with others is added
        # when the ORM compiles the statement, not in its WHERE clause.
        or mapper.single
        or len(mapper.tables) != 1
        or not _says_only_where(scoped, related)
    ):
        return None
    return scoped.whereclause


def _says_only_where(scoped: Any, related: type) -> bool:
    """Whether *scoped* is ``select(related)`` narrowed by a WHERE clause alone.

    Criteria on *related*'s own tables mean the same wherever they are put.
    Anything more - joins, limits, grouping, nested selects, raw SQL, or
    criteria the WHERE clause does not hold, such as ``with_loader_criteria``
    and other options the ORM applies when it compiles the statement - does
    not.
    """
    from sqlalchemy import Select, select
    from sqlalchemy import inspect as sa_inspect
    from sqlalchemy.sql import visitors
    from sqlalchemy.sql.elements import TextClause
    from sqlalchemy.sql.selectable import SelectBase

    if not isinstance(scoped, Select) or (
        scoped._limit_clause is not None
        or scoped._offset_clause is not None
        or scoped._group_by_clauses
        or scoped._having_criteria
        or scoped._distinct
        or scoped._setup_joins
        or scoped._from_obj
        or scoped._with_options
        or [d.get("entity") for d in scoped.column_descriptions] != [related]
        or scoped.get_final_froms() != select(related).get_final_froms()
    ):
        return False
    tables = sa_inspect(related).tables
    where = scoped.whereclause
    return where is None or not any(
        isinstance(element, (SelectBase, TextClause))
        or not any(getattr(element, "table", tables[0]) is table for table in tables)
        for element in visitors.iterate(where)
    )


#: Marks an expression SQLAlchemy leaves as it is when it reads the ones around
#: it off an alias.
_AS_WRITTEN = {"no_replacement_traverse": True}


def _sa_aliased_hop(relationship_prop: Any) -> tuple[Any, Any, Any | None]:
    """*relationship_prop* to an alias of its table, for rows read further in.

    A filter can come back to a table it has been through (a post, its author,
    their posts), and unaliased the inner of the two rows is the one its
    columns name. Returns the relationship, what reads an expression over the
    related class off the alias, and the criterion for the alias's rows to be
    of that class.
    """
    from sqlalchemy.orm import aliased
    from sqlalchemy.sql.util import ClauseAdapter

    mapper = relationship_prop.property.mapper
    # An alias of a class with no table of its own is given its discriminator
    # unaliased by ``any()``, so the class that has the table is aliased.
    whole = mapper
    while whole.single:
        whole = whole.inherits
    entity = aliased(whole.class_)
    adapter = ClauseAdapter(sa_inspect(entity).selectable)
    of_class = (
        None
        if whole is mapper
        else mapper.polymorphic_on.in_(
            [each.polymorphic_identity for each in mapper.self_and_descendants]
        )
    )
    return relationship_prop.of_type(entity), adapter.traverse, of_class


def _sa_column(model: type, name: str) -> Any:
    """The SQL expression of *model*'s column attribute *name*."""
    return getattr(model, name).expression


def _sa_related_value(
    relationship_prop: Any, criteria: list[Any], value: Any = None, column: Any = None
) -> Any:
    """What *value* makes of a to-many relationship's rows meeting *criteria*.

    Read off the ``EXISTS`` that ``any()`` builds, so the join, the aliases of a
    relationship back to its own table and the correlation are those an
    ``object:`` hop gets. *value* is given *column* as the related rows have
    it; without one, the rows are counted. Through a ``secondary``, which can
    link a pair of rows more than once, each related row is read once.
    """
    from sqlalchemy import and_, func, select

    exists = (
        relationship_prop.any(and_(*criteria))
        if criteria
        else (relationship_prop.any())
    )
    related = exists.element.element
    prop = relationship_prop.property
    if prop.secondary is None:
        read = func.count() if value is None else value(column)
        return related.with_only_columns(read).scalar_subquery()
    # The related rows' own FROM, which any() lists ahead of the secondary.
    rows = related._from_obj[0]
    # Kept from the adaption of an enclosing any() on the same table, as any()
    # keeps its own criteria.
    keys = [
        rows.corresponding_column(key)._annotate(_AS_WRITTEN)
        for key in sa_inspect(prop.mapper.class_).primary_key
    ]
    if value is not None:
        once = related.with_only_columns(
            *(key.label(f"_orm_key{i}") for i, key in enumerate(keys)),
            column.label("_orm_value"),
        )
        once = once.distinct().subquery()
        return select(value(once.c._orm_value)).scalar_subquery()
    if len(keys) == 1:
        return related.with_only_columns(
            func.count(keys[0].distinct())
        ).scalar_subquery()
    # Not every database counts distinct tuples, so the groups are counted: as
    # many rows as there are groups, each holding their number, or none.
    groups = related.with_only_columns(func.count().over()).group_by(*keys).limit(1)
    return func.coalesce(groups.scalar_subquery(), 0)


def _sa_filter_aggregate(function: str, column: Any, dialect: str) -> Any:
    """The SQL aggregate *function* of *column*, typed as a bound on it is bound."""
    from sqlalchemy import Float, type_coerce

    value = _sa_aggregate(function, column, dialect)
    # A bound on whole numbers' total or average need not be a whole number.
    if function == "avg" or (
        function == "sum" and _sa_python_type(column.type) is not Decimal
    ):
        return type_coerce(value, Float)
    return value


def _sa_aggregate_clause(
    relationship_prop: Any,
    model: type,
    criteria: list[Any],
    bounds: list[Any],
    read: Any,
    dialect: str,
    max_in_list_size: int,
) -> Any:
    """Whether what each of *bounds* reads over a relationship's rows passes it.

    *read* reads an expression over *model*, the related class, off the alias
    *relationship_prop* leads to.
    """
    from sqlalchemy import and_, func

    clauses = []
    for bound in bounds:
        column = read(_sa_column(model, bound.column))._annotate(_AS_WRITTEN)
        value = _sa_related_value(
            relationship_prop,
            criteria,
            partial(_sa_filter_aggregate, bound.function, dialect=dialect),
            column,
        )
        if bound.function == "sum":
            value = func.coalesce(value, 0, type_=value.type)
        clauses += _build_lookup_clauses(
            value, bound.lookup, max_in_list_size=max_in_list_size
        )
    return and_(*clauses)


def _sa_compare_clause(compare: Any, row: FilterRow, info: Any, dialect: str) -> Any:
    """Whether the column *compare* names passes each of its tests on *row*."""
    from sqlalchemy import and_

    comparison = read_comparison(compare, row, info)
    left = comparison.column
    clauses = []
    for test, operand in comparison.tests:
        column = _sa_column(operand.column.row.model, operand.column.name)
        if operand.up:
            if operand.column.row.source is not None:
                column = operand.column.row.source(column)
            column = column._annotate(_AS_WRITTEN)
        if operand.times is not None:
            column = column * operand.times
        # A date tested against a datetime is read as the start of its day.
        as_datetime = DATETIME in (left.kind, operand.kind)
        right = _sa_moved(
            column,
            operand.column.kind,
            operand.plus,
            as_datetime=as_datetime,
            dialect=dialect,
        )
        tested = _sa_moved(
            _sa_column(left.row.model, left.name),
            left.kind,
            None,
            as_datetime=as_datetime,
            dialect=dialect,
        )
        clauses.append(getattr(tested, _LOOKUP_TO_SA_OP[test])(right))
    return and_(*clauses)


def _sa_moved(
    column: Any, kind: str, by: Any, *, as_datetime: bool, dialect: str
) -> Any:
    """*column*, of *kind*, moved *by* a number or a duration, or as it is.

    SQLite keeps a date and a datetime as text, compared as text, so there a
    date read *as_datetime* is given a time, and a moved one is written as the
    column's own values are, down to the fraction of a second.
    """
    from sqlalchemy import String, func, type_coerce

    if not isinstance(by, datetime.timedelta) and by is not None:
        return column + by
    if dialect == "sqlite":
        if kind == DATE and as_datetime:
            column = type_coerce(column, String).op("||")(" 00:00:00.000000")
        if by is None:
            return column
        text = type_coerce(column, String)
        if not as_datetime:
            return func.strftime("%Y-%m-%d", text, f"{by.days:+d} days", type_=String)
        seconds = by.days * 86_400 + by.seconds
        whole = func.strftime(
            "%Y-%m-%d %H:%M:%S",
            func.substr(text, 1, 19),
            f"{seconds:+d} seconds",
            type_=String,
        )
        return whole.op("||")(func.substr(text, 20))
    if by is None:
        return column
    if not dialect.startswith("postgres"):
        raise ValueError(
            f"Adding a duration in a filter is supported on PostgreSQL and "
            f"SQLite, not {dialect}."
        )
    return column + by


def _build_sa_filter(
    filter_input: Any,
    model: type,
    *,
    query: Any = None,
    info: Any = None,
    backend: Any = None,
    max_depth: int = 10,
    max_branches: int = 50,
    enable_regex: bool = False,
    max_in_list_size: int = 500,
    _depth: int = 0,
    _on_query: bool = True,
    _row: FilterRow | None = None,
) -> tuple[Any, Any]:
    """Return ``(clause | None, query)``.

    A ``@filter_field`` narrows *query* itself only while the filter so far
    is a plain AND at the top (``_on_query``). Anywhere else - under
    ``not:``, ``any:``, ``oneOf:`` or ``object:`` - it becomes a clause.
    *_row* is the row the filter is about, for a comparison further in to read.
    """
    from sqlalchemy import and_, not_, or_

    if _depth > max_depth:
        raise ValueError(f"Filter nesting exceeds maximum depth of {max_depth}")

    if filter_input is None or filter_input is strawberry.UNSET:
        return None, query

    fields = filter_input.__class__.__dataclass_fields__
    custom_filters = getattr(type(filter_input), "_custom_filters", {})
    row = _row or FilterRow(type(filter_input), model)
    dialect = getattr(backend, "_dialect", "postgresql")
    recurse_kw = dict(
        query=query,
        info=info,
        backend=backend,
        max_depth=max_depth,
        max_branches=max_branches,
        enable_regex=enable_regex,
        max_in_list_size=max_in_list_size,
        _depth=_depth + 1,
        _on_query=False,
        _row=row,
    )

    for key in fields:
        val = getattr(filter_input, key)
        if val is strawberry.UNSET or val is None:
            continue

        if key == "is_null":
            from strawberry_orm.backends._base import _FILTER_RELATION_PRESENCE_ERROR

            raise ValueError(_FILTER_RELATION_PRESENCE_ERROR)
        elif is_count_arm(filter_input, key):
            raise ValueError(COUNT_MISPLACED)
        elif is_aggregate_arm(filter_input, key):
            raise ValueError(AGGREGATE_MISPLACED)
        elif is_compare_arm(filter_input, key):
            return _sa_compare_clause(val, row, info, dialect), query
        elif key == "field":
            clause = _build_sa_field_clause(
                val,
                model,
                enable_regex=enable_regex,
                max_in_list_size=max_in_list_size,
                max_regex_text_length=getattr(
                    backend, "_max_regex_text_length", MAX_REGEX_TEXT_LENGTH
                ),
            )
            return clause, query
        elif key == "object":
            obj_fields = val.__class__.__dataclass_fields__
            for rel_name in obj_fields:
                nested_filter = getattr(val, rel_name)
                if nested_filter is strawberry.UNSET or nested_filter is None:
                    continue
                relationship_prop = getattr(model, rel_name)
                # Traversal reaches the related table directly, so the related
                # type's row scoping has to be re-applied here or it is bypassed.
                aggregate = relation_aggregate(nested_filter)
                aliased = aggregate is not None or reads_outer_rows(nested_filter)
                scope_criteria, query = _sa_relation_scope_criteria(
                    backend, model, rel_name, info, query, aliased=aliased
                )
                is_null_val = getattr(nested_filter, "is_null", strawberry.UNSET)
                if is_null_val is not strawberry.UNSET and is_null_val is not None:
                    if relationship_prop.property.uselist:
                        # "Has none" must mean "has none the caller can see".
                        present = (
                            relationship_prop.any()
                            if scope_criteria is None
                            else relationship_prop.any(scope_criteria)
                        )
                        return (not_(present) if is_null_val else present), query
                    if scope_criteria is not None:
                        # "Has a related row" must mean "has a *visible* one".
                        present = relationship_prop.has(scope_criteria)
                        return (not_(present) if is_null_val else present), query
                    if relationship_prop.property.direction.name != "MANYTOONE" or (
                        not _sa_joins_on_keys(relationship_prop.property)
                    ):
                        # A reverse one-to-one's local column is this row's
                        # own key, which is never NULL. A join that says more
                        # than its keys can leave out the row a key names.
                        present = relationship_prop.has()
                        return (not_(present) if is_null_val else present), query
                    local_col = list(relationship_prop.property.local_columns)[0]
                    clause = (
                        local_col.is_(None) if is_null_val else local_col.isnot(None)
                    )
                    return clause, query
                rel_model = relationship_prop.property.mapper.class_
                rel_row = row.hop(type(nested_filter), rel_model)
                of_class = None
                if aliased:
                    relationship_prop, rel_row.source, of_class = _sa_aliased_hop(
                        relationship_prop
                    )

                def _criteria(
                    *criteria: Any, read: Any = rel_row.source, also: Any = of_class
                ) -> list[Any]:
                    given = [c for c in (also, *criteria) if c is not None]
                    return given if read is None else [read(c) for c in given]

                if aggregate is not None:
                    if not relationship_prop.property.uselist:
                        refuse_to_one_aggregate(rel_name)
                    bounds = aggregate_bounds(aggregate)
                    with past_a_hop():
                        where, query = _build_sa_filter(
                            aggregate.where,
                            rel_model,
                            **{
                                **recurse_kw,
                                "query": query,
                                "_depth": _depth + 2,
                                "_row": rel_row,
                            },
                        )
                    return _sa_aggregate_clause(
                        relationship_prop,
                        rel_model,
                        _criteria(scope_criteria, where),
                        bounds,
                        rel_row.source,
                        dialect,
                        max_in_list_size,
                    ), query
                count = relation_count(nested_filter)
                if count is not None:
                    if not relationship_prop.property.uselist:
                        refuse_to_one_count(rel_name)
                    bounds = count_bounds(count)
                    with past_a_hop():
                        where, query = _build_sa_filter(
                            count.where,
                            rel_model,
                            **{
                                **recurse_kw,
                                "query": query,
                                "_depth": _depth + 2,
                                "_row": rel_row,
                            },
                        )
                    counted = _sa_related_value(
                        relationship_prop, _criteria(scope_criteria, where)
                    )
                    return and_(
                        *(
                            COUNT_BOUNDS[bound](counted, value)
                            for bound, value in bounds.items()
                        )
                    ), query
                reference = _sa_reference_key(relationship_prop)
                if reference is not None:
                    local_col, key = reference
                    fk_clause = build_reference_object_filter_clause(
                        nested_filter,
                        key=key,
                        build_field_clause=_build_sa_reference_field_clause,
                        custom_filter_keys=frozenset(custom_filters.keys()),
                        max_branches=max_branches,
                        max_depth=max_depth,
                        depth=_depth + 1,
                        key_is_set=local_col.isnot(None),
                        local_col=local_col,
                        enable_regex=enable_regex,
                        max_in_list_size=max_in_list_size,
                    )
                    if fk_clause is not None:
                        if scope_criteria is not None:
                            fk_clause = and_(
                                relationship_prop.has(scope_criteria), fk_clause
                            )
                        return fk_clause, query
                with past_a_hop():
                    inner, query = _build_sa_filter(
                        nested_filter,
                        rel_model,
                        **{**recurse_kw, "query": query, "_row": rel_row},
                    )
                if inner is not None:
                    inner = and_(*_criteria(scope_criteria, inner))
                    if relationship_prop.property.uselist:
                        return relationship_prop.any(inner), query
                    else:
                        return relationship_prop.has(inner), query
        elif key == "all":
            if len(val) > max_branches:
                raise ValueError(
                    f"Filter has {len(val)} branches; maximum is {max_branches}"
                )
            clauses = []
            for f in val:
                sub_clause, query = _build_sa_filter(
                    f, model, **{**recurse_kw, "query": query, "_on_query": _on_query}
                )
                if sub_clause is not None:
                    clauses.append(sub_clause)
            return (and_(*clauses) if clauses else None), query
        elif key == "any":
            if len(val) > max_branches:
                raise ValueError(
                    f"Filter has {len(val)} branches; maximum is {max_branches}"
                )
            clauses = []
            for f in val:
                sub_clause, query = _build_sa_filter(
                    f, model, **{**recurse_kw, "query": query}
                )
                if sub_clause is not None:
                    clauses.append(sub_clause)
            return (or_(*clauses) if clauses else None), query
        elif key == "not_":
            inner, query = _build_sa_filter(
                val, model, **{**recurse_kw, "query": query}
            )
            return (not_(inner) if inner is not None else None), query
        elif key == "one_of":
            if len(val) > max_branches:
                raise ValueError(
                    f"Filter has {len(val)} branches; maximum is {max_branches}"
                )
            clauses = []
            for f in val:
                sub_clause, query = _build_sa_filter(
                    f, model, **{**recurse_kw, "query": query}
                )
                if sub_clause is not None:
                    clauses.append(sub_clause)
            return (or_(*clauses) if clauses else None), query
        elif key in custom_filters:
            if not _on_query:
                clause = _sa_custom_filter_clause(
                    custom_filters[key], filter_input, model, val, info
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


def _sa_custom_filter_clause(
    handler: Any, filter_input: Any, model: type, value: Any, info: Any
) -> Any:
    """A ``@filter_field`` as a condition on rows of *model*.

    The handler narrows a query of its own over *model*, and the rows it
    keeps are matched by key, so the condition can be negated, made one
    alternative of several, or tested on a related row.
    """
    from sqlalchemy import select as sa_select

    narrowed = invoke_custom_callback(
        handler, filter_input, query=sa_select(model), value=value, info=info
    )
    return _whole_key_in(_get_sa_pk_columns(model), _kept_keys(narrowed))


def _sa_reference_key(relationship_prop: Any) -> tuple[Any, str] | None:
    """The parent's foreign key column and the related key it holds.

    Only a many-to-one whose foreign key holds the related primary key, and
    whose join says nothing more: the key is then on the parent's own row,
    and comparing it needs no join.
    """
    from sqlalchemy.orm import MANYTOONE

    prop = relationship_prop.property
    if (
        prop.direction is not MANYTOONE
        or len(prop.local_remote_pairs) != 1
        or not _sa_joins_on_keys(prop)
    ):
        return None
    local_col, remote_col = prop.local_remote_pairs[0]
    primary_key = prop.mapper.primary_key
    if len(primary_key) != 1 or primary_key[0] is not remote_col:
        return None
    return local_col, prop.mapper.get_property_by_column(remote_col).key


def _build_sa_field_clause(
    field_input: Any,
    model: type,
    *,
    enable_regex: bool = False,
    max_in_list_size: int = 500,
    max_regex_text_length: int = MAX_REGEX_TEXT_LENGTH,
) -> Any:
    """Translate a *Field input (e.g. UserField) into column-level conditions."""
    from sqlalchemy import and_

    clauses = []
    fields = field_input.__class__.__dataclass_fields__

    for col_name in fields:
        lookup = getattr(field_input, col_name)
        if lookup is strawberry.UNSET or lookup is None:
            continue

        column = getattr(model, col_name, None)
        if column is None:
            continue

        col_clauses = _build_lookup_clauses(
            column,
            lookup,
            enable_regex=enable_regex,
            max_in_list_size=max_in_list_size,
            max_regex_text_length=max_regex_text_length,
        )
        clauses.extend(col_clauses)

    if not clauses:
        return None
    return and_(*clauses) if len(clauses) > 1 else clauses[0]


def _escape_like(val: str) -> str:
    """Escape SQL LIKE wildcards so they are treated as literals."""
    return val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _coerce_reference_value(column: Any, val: Any) -> Any:
    """*val*, an ID, as *column* holds it; never guessed from how it reads.

    ``"00123"`` keys a text column as itself, not as the integer 123.
    """
    if isinstance(val, list):
        return [_coerce_reference_value(column, item) for item in val]
    try:
        python_type = column.type.python_type
    except NotImplementedError:
        return val
    if python_type not in (int, uuid.UUID) or isinstance(val, python_type):
        return val
    try:
        return python_type(str(val))
    except ValueError:
        raise ValueError(f"{quoted(val)} is not a valid ID.") from None


def _build_reference_lookup_clauses(
    column: Any,
    lookup: Any,
    *,
    max_in_list_size: int = 500,
) -> list[Any]:
    if not is_reference_lookup(lookup):
        raise TypeError("Expected ReferenceLookup for FK / reference filtering.")

    clauses = []
    fields = lookup.__class__.__dataclass_fields__

    for op_name in fields:
        val = getattr(lookup, op_name)
        if val is strawberry.UNSET or val is None:
            continue

        if op_name == "is_null":
            clauses.append(column.is_(None) if val else column.isnot(None))
            continue
        val = _coerce_reference_value(column, val)
        if op_name in ("in_list", "not_in_list"):
            if len(val) > max_in_list_size:
                raise ValueError(
                    f"in_list/not_in_list has {len(val)} items; "
                    f"maximum is {max_in_list_size}"
                )
            if op_name == "in_list":
                clauses.append(column.in_(val))
            else:
                clauses.append(column.notin_(val))
        elif op_name == "neq":
            clauses.append(column != val)
        elif op_name == "exact":
            clauses.append(column == val)

    return clauses


def _build_sa_reference_field_clause(
    field_input: Any,
    *,
    local_col: Any,
    enable_regex: bool = False,
    max_in_list_size: int = 500,
) -> Any:
    from sqlalchemy import and_

    clauses: list[Any] = []
    fields = field_input.__class__.__dataclass_fields__

    for col_name in fields:
        lookup = getattr(field_input, col_name)
        if lookup is strawberry.UNSET or lookup is None:
            continue
        if is_reference_lookup(lookup):
            clauses.extend(
                _build_reference_lookup_clauses(
                    local_col,
                    lookup,
                    max_in_list_size=max_in_list_size,
                )
            )
        elif is_fk_shortcut_lookup(lookup):
            clauses.extend(
                _build_lookup_clauses(
                    local_col,
                    lookup,
                    enable_regex=enable_regex,
                    max_in_list_size=max_in_list_size,
                )
            )
        else:
            raise TypeError(
                f"Expected ReferenceLookup or FK-mappable IntComparisonLookup "
                f"for reference field '{col_name}'."
            )

    return and_(*clauses) if clauses else None


def _build_lookup_clauses(
    column: Any,
    lookup: Any,
    *,
    enable_regex: bool = False,
    max_in_list_size: int = 500,
    max_regex_text_length: int = MAX_REGEX_TEXT_LENGTH,
) -> list[Any]:
    """Translate a single lookup object (e.g. StringLookup) into clauses."""
    if is_reference_lookup(lookup):
        return _build_reference_lookup_clauses(
            column,
            lookup,
            max_in_list_size=max_in_list_size,
        )

    clauses = []
    fields = lookup.__class__.__dataclass_fields__

    for op_name in fields:
        val = getattr(lookup, op_name)
        if val is strawberry.UNSET or val is None:
            continue

        if op_name == "is_null":
            clauses.append(column.is_(None) if val else column.isnot(None))
        elif op_name in ("in_list", "not_in_list"):
            if len(val) > max_in_list_size:
                raise ValueError(
                    f"in_list/not_in_list has {len(val)} items; "
                    f"maximum is {max_in_list_size}"
                )
            values = [_column_value(column, item) for item in val]
            if op_name == "in_list":
                clauses.append(column.in_(values))
            else:
                clauses.append(column.notin_(values))
        elif op_name == "range":
            clauses.append(
                column.between(
                    _column_value(column, val.start), _column_value(column, val.end)
                )
            )
        elif op_name == "contains":
            clauses.append(column.contains(val, autoescape=True))
        elif op_name == "i_contains":
            clauses.append(column.ilike(f"%{_escape_like(val)}%", escape="\\"))
        elif op_name == "starts_with":
            clauses.append(column.startswith(val, autoescape=True))
        elif op_name == "i_starts_with":
            clauses.append(column.ilike(f"{_escape_like(val)}%", escape="\\"))
        elif op_name == "ends_with":
            clauses.append(column.endswith(val, autoescape=True))
        elif op_name == "i_ends_with":
            clauses.append(column.ilike(f"%{_escape_like(val)}", escape="\\"))
        elif op_name in ("regex", "i_regex"):
            if not enable_regex:
                raise ValueError(
                    "Regex filters are disabled. Pass enable_regex_filters=True to enable."
                )
            ignore_case = op_name == "i_regex"
            check_regex(val, ignore_case=ignore_case)
            clauses.append(
                _bounded_regexp(
                    column, val, max_regex_text_length, ignore_case=ignore_case
                )
            )
        elif op_name in ("exact", "neq", "gt", "gte", "lt", "lte"):
            sa_op = _LOOKUP_TO_SA_OP[op_name]
            clauses.append(getattr(column, sa_op)(_column_value(column, val)))

    return clauses


def _bounded_regexp(
    column: Any, pattern: str, max_length: int, *, ignore_case: bool = False
) -> Any:
    """*column* matches *pattern*, and is at most *max_length* long.

    The regex is given NULL past the bound, so in whatever order the
    database runs the two, it never reads a longer value.
    """
    from sqlalchemy import and_, case, func

    short = func.length(column) <= max_length
    bounded = case((short, column))
    if ignore_case:
        match = bounded.regexp_match(_PatternIgnoringCase(pattern), flags="i")
    else:
        match = bounded.regexp_match(pattern)
    return and_(short, match)


class _PatternIgnoringCase(FunctionElement):
    """A pattern for ``regexp_match(flags="i")``, which SQLite's compiler drops."""

    name = "strawberry_orm_pattern_ignoring_case"
    type = String()
    inherit_cache = True


@compiles(_PatternIgnoringCase)
def _compile_pattern(element: Any, compiler: Any, **kw: Any) -> str:
    return compiler.process(element.clauses, **kw)


@compiles(_PatternIgnoringCase, "sqlite")
def _compile_pattern_on_sqlite(element: Any, compiler: Any, **kw: Any) -> str:
    return f"('(?i)' || {compiler.process(element.clauses, **kw)})"


def _column_value(column: Any, value: Any) -> Any:
    """*value* as *column* holds it.

    Date and time lookups take ISO 8601 text. Compared as text, the value is
    bound as ``VARCHAR``, which PostgreSQL will not compare with a date; read
    as a ``date``, ``datetime`` or ``time``, it is bound in the column's type.
    """
    column_type = getattr(column, "type", None)
    if not isinstance(value, str) or column_type is None:
        return value
    python_type = _sa_python_type(column_type)
    try:
        if python_type is datetime.datetime:
            return datetime.datetime.fromisoformat(value)
        if python_type is datetime.date:
            try:
                return datetime.date.fromisoformat(value)
            except ValueError:
                return datetime.datetime.fromisoformat(value).date()
        if python_type is datetime.time:
            return datetime.time.fromisoformat(value)
    except ValueError:
        raise ValueError(
            f"{quoted(value)} is not an ISO 8601 {python_type.__name__}."
        ) from None
    return value


# ---------------------------------------------------------------------------
# Ordering translation
# ---------------------------------------------------------------------------


def _build_sa_ordering(
    order_input: Any,
    model: type,
    *,
    query: Any = None,
    info: Any = None,
    backend: Any = None,
) -> tuple[list[Any], list[Any], Any]:
    """Return ``(clauses, joins, query)``."""
    clauses: list[Any] = []
    joins: list[Any] = []
    fields = order_input.__class__.__dataclass_fields__
    custom_orders = getattr(type(order_input), "_custom_orders", {})

    for key in fields:
        val = getattr(order_input, key)
        if val is strawberry.UNSET or val is None:
            continue

        if key == "field":
            clauses.extend(_build_sa_order_field(val, model))
        elif key == "object":
            obj_fields = val.__class__.__dataclass_fields__
            for rel_name in obj_fields:
                nested = getattr(val, rel_name)
                if nested is strawberry.UNSET or nested is None:
                    continue
                if backend is not None:
                    backend.reject_scoped_order_traversal(
                        model, rel_name, type(order_input)
                    )
                relationship_prop = getattr(model, rel_name)
                rel_model = relationship_prop.property.mapper.class_
                joins.append(relationship_prop)
                sub_clauses, sub_joins, query = _build_sa_ordering(
                    nested, rel_model, query=query, info=info, backend=backend
                )
                clauses.extend(sub_clauses)
                joins.extend(sub_joins)
        elif key in custom_orders:
            query = invoke_custom_callback(
                custom_orders[key],
                order_input,
                query=query,
                value=val,
                info=info,
            )

    return clauses, joins, query


def _truncate(column: Any, interval: Any, dialect: str) -> Any:
    """*column* cut down to the start of its *interval*.

    PostgreSQL cuts a ``timestamptz`` in the session's time zone. SQLite keeps
    datetimes as text, so the start of the period is rendered as ISO text.
    """
    from sqlalchemy import Date, DateTime, Integer, cast, func

    from strawberry_orm.grouping import SQLITE_PERIOD_START

    is_datetime = isinstance(column.type, DateTime)
    if dialect.startswith("postgres"):
        truncated = func.date_trunc(interval.value.lower(), column)
        return truncated if is_datetime else cast(truncated, Date)
    if dialect == "sqlite":
        fmt = "%Y-%m-%dT%H:%M:%S" if is_datetime else "%Y-%m-%d"
        if interval is DateGroupByInterval.QUARTER:
            months_in = (cast(func.strftime("%m", column), Integer) - 1) % 3
            modifiers: tuple[Any, ...] = (
                "start of month",
                func.printf("-%d months", months_in),
            )
        else:
            modifiers = SQLITE_PERIOD_START[interval]
        return func.strftime(fmt, column, *modifiers)
    raise ValueError(
        f"Grouping by a date interval is supported on PostgreSQL and SQLite, "
        f"not {dialect}."
    )


def _build_sa_agg_cols(
    model: type,
    requested: dict[str, Any],
    *,
    custom_fields: list[tuple[str, Any, type]] | None = None,
    info: Any = None,
    dialect: str = "postgresql",
) -> list[Any]:
    """Build aggregate column expressions based on requested aggregates."""
    from sqlalchemy import func

    agg_cols: list[Any] = []
    if requested.get("count"):
        agg_cols.append(func.count().label("_count"))
    for func_name in _AGGREGATES:
        for fname in requested.get(func_name, []):
            col = getattr(model, fname, None)
            if col is not None:
                agg_cols.append(
                    _sa_aggregate(func_name, col, dialect).label(
                        f"_{func_name}_{fname}"
                    )
                )
    if custom_fields:
        columns = model.__table__.c  # type: ignore[attr-defined]
        for field_name, handler, _rtype in custom_fields:
            expr = _invoke_aggregate_handler(handler, columns, info=info)
            if expr is not None:
                agg_cols.append(expr.label(f"_custom_{field_name}"))
    return agg_cols


def _order_parts(clause: Any) -> tuple[Any, bool, str | None]:
    """``(expression, descending, nulls)`` for one ORDER BY clause."""
    from sqlalchemy.sql import operators
    from sqlalchemy.sql.elements import UnaryExpression

    descending = False
    nulls: str | None = None
    while isinstance(clause, UnaryExpression) and clause.modifier in (
        operators.asc_op,
        operators.desc_op,
        operators.nulls_first_op,
        operators.nulls_last_op,
    ):
        if clause.modifier is operators.desc_op:
            descending = True
        elif clause.modifier is operators.nulls_first_op:
            nulls = "first"
        elif clause.modifier is operators.nulls_last_op:
            nulls = "last"
        clause = clause.element
    return clause, descending, nulls


def _sa_connection_ordering(
    query: Any,
    order_input: Any,
    model: type,
    *,
    backend: Any = None,
    info: Any = None,
) -> tuple[list[Any], list[Any], list[Any]]:
    """The order the connection reads its rows in, the joins it needs, and the
    statements whose row criteria the ordered statement has to carry.

    The client's ``order`` when given, else the query's own. An order through
    a to-many relation is left out: its join would repeat rows. The set an
    ``objects:`` reads is one value per row, and stays. A query's own
    clauses are kept only when they read the model's table, the one thing a
    select over the model's rows is sure to have.
    """
    from strawberry_orm.grouping import SetOrder, order_terms

    if not order_input:
        table = model.__table__  # type: ignore[attr-defined]
        return (
            [
                clause
                for clause in query._order_by_clauses
                if getattr(_order_parts(clause)[0], "table", None) is table
            ],
            [],
            [],
        )
    clauses: list[Any] = []
    joins: list[Any] = []
    carried: list[Any] = []
    for term in order_terms(backend, model, order_input):
        if isinstance(term, SetOrder):
            clause, rows = backend._set_order(model, term, info)
            clauses.append(clause)
            carried.append(rows)
        else:
            _sa_order_clauses(term, model, (), clauses, joins, backend=backend)
    return clauses, joins, carried


def _sa_order_clauses(
    order_input: Any,
    model: type,
    path: tuple[Any, ...],
    clauses: list[Any],
    joins: list[Any],
    *,
    backend: Any,
) -> None:
    """Collect one order input's column clauses, and the joins they need."""
    for key in order_input.__class__.__dataclass_fields__:
        value = getattr(order_input, key)
        if value is strawberry.UNSET or value is None:
            continue
        if key == "field":
            if path:
                joins.extend(join for join in path if join not in joins)
            clauses.extend(_build_sa_order_field(value, model))
        elif key == "object":
            for relation in value.__class__.__dataclass_fields__:
                nested = getattr(value, relation)
                if nested is strawberry.UNSET or nested is None:
                    continue
                backend.reject_scoped_order_traversal(
                    model, relation, type(order_input)
                )
                join = getattr(model, relation)
                if join.property.uselist:
                    continue
                _sa_order_clauses(
                    nested,
                    join.property.mapper.class_,
                    (*path, join),
                    clauses,
                    joins,
                    backend=backend,
                )


def _sa_aggregate(name: str, column: Any, dialect: str) -> Any:
    """The SQL aggregate *name* of *column*."""
    from sqlalchemy import Float, func, type_coerce

    if name == "median":
        refuse_median(dialect)
        return type_coerce(func.percentile_cont(0.5).within_group(column), Float)
    return getattr(func, name)(column)


def _sa_group_ordering(clauses: list[Any], dialect: str) -> tuple[list[Any], list[Any]]:
    """Order groups as their first rows come in the connection's order.

    Read in that order, a group starts at its least value of each clause, or
    its greatest for a descending one, so groups are ranked by those. A
    clause on a column the database cannot take the least of is left out.
    """
    from sqlalchemy import func

    firsts: list[Any] = []
    ordering: list[Any] = []
    for clause in clauses:
        expr, descending, nulls = _order_parts(clause)
        expr = _sa_rankable(expr, dialect)
        if expr is None:
            continue
        name = f"_o{len(firsts)}"
        first = (func.max if descending else func.min)(expr).label(name)
        ranked = first.desc() if descending else first.asc()
        if nulls == "first":
            ranked = ranked.nulls_first()
        elif nulls == "last":
            ranked = ranked.nulls_last()
        firsts.append(first)
        ordering.append(ranked)
    return firsts, ordering


def _sa_rankable(expr: Any, dialect: str) -> Any:
    """*expr* as a value PostgreSQL has a ``MIN`` and ``MAX`` of, or ``None``.

    PostgreSQL has neither for a UUID nor a boolean. A UUID's text sorts as
    the UUID does, and a boolean's integer as the boolean does, false first.
    A type is judged as it is stored on *dialect*: a ``TypeDecorator`` may
    keep a UUID as text on one database and as a UUID on another.
    """
    from sqlalchemy import Integer, String, TypeDecorator, cast

    column_type = expr.type.dialect_impl(_sa_dialect(dialect))
    while isinstance(column_type, TypeDecorator):
        column_type = column_type.impl
    kinds = {cls.__name__ for cls in type(column_type).__mro__}
    if "Uuid" in kinds:
        return cast(expr, String)
    if "Boolean" in kinds:
        return cast(expr, Integer)
    if kinds & _SA_UNRANKABLE_TYPES:
        return None
    return expr


@functools.cache
def _sa_dialect(name: str) -> Any:
    """The SQLAlchemy dialect *name* configures, or a generic one."""
    from sqlalchemy.engine import default, make_url
    from sqlalchemy.exc import ArgumentError, NoSuchModuleError

    if name.startswith("postgres"):
        name = "postgresql"
    try:
        return make_url(f"{name}://").get_dialect()()
    except (ArgumentError, NoSuchModuleError):
        return default.DefaultDialect()


def _build_sa_order_field(field_input: Any, model: type) -> list[Any]:
    from sqlalchemy import asc, desc

    clauses: list[Any] = []
    fields = field_input.__class__.__dataclass_fields__

    for col_name in fields:
        direction = getattr(field_input, col_name)
        if direction is strawberry.UNSET or direction is None:
            continue

        column = getattr(model, col_name, None)
        if column is None:
            continue

        dir_value = direction.value if hasattr(direction, "value") else str(direction)

        if dir_value.startswith("ASC"):
            clause = asc(column)
            if "NULLS_FIRST" in dir_value:
                clause = clause.nullsfirst()
            elif "NULLS_LAST" in dir_value:
                clause = clause.nullslast()
        else:
            clause = desc(column)
            if "NULLS_FIRST" in dir_value:
                clause = clause.nullsfirst()
            elif "NULLS_LAST" in dir_value:
                clause = clause.nullslast()

        clauses.append(clause)

    return clauses
