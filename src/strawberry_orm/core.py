"""StrawberryORM: unified entry point that delegates to the active backend."""

from __future__ import annotations

import os
import typing as _typing
import warnings
from collections.abc import Callable, Iterable, Mapping, Sequence
from functools import cached_property, partial, wraps
from inspect import Parameter, isawaitable, iscoroutinefunction, signature
from types import UnionType
from typing import Any, Literal

import strawberry
from strawberry import relay
from strawberry.annotation import StrawberryAnnotation
from strawberry.extensions import SchemaExtension
from strawberry.extensions.field_extension import (
    AsyncExtensionResolver,
    FieldExtension,
    SyncExtensionResolver,
)
from strawberry.types.arguments import StrawberryArgument
from strawberry.types.cast import cast as strawberry_cast

from strawberry_orm._async import (
    AwaitableOrValue,
    await_maybe,
    await_maybe_blocking,
    converting_resolver,
    in_async_context,
    keep_annotations,
    run_orm_work,
    run_orm_work_blocking,
)
from strawberry_orm.backends.protocol import Backend
from strawberry_orm.cover import build_covered, reached_types
from strawberry_orm.fields import check_resolver_signature, check_scope_signature
from strawberry_orm.mutations import MutationNamespace
from strawberry_orm.tags import field_metadata, served, tagged_schema_class
from strawberry_orm.types import FieldDefinition, FieldHints, look_up_names

BackendName = Literal["django", "sqlalchemy", "tortoise"]


def _extract_list_element(ann: Any) -> Any:
    """Return *T* from ``list[T]`` or ``list[T] | None``, or ``None``."""
    ann = _unwrap_optional_annotation(ann)
    if _typing.get_origin(ann) is list:
        args = _typing.get_args(ann)
        if args:
            return args[0]
    return None


def _unwrap_optional_annotation(ann: Any) -> Any:
    origin = _typing.get_origin(ann)
    if origin not in (_typing.Union, UnionType):
        return ann

    args = [arg for arg in _typing.get_args(ann) if arg is not type(None)]
    if len(args) == 1:
        return _unwrap_optional_annotation(args[0])
    return ann


def _extract_connection_node(ann: Any) -> Any:
    ann = _unwrap_optional_annotation(ann)
    origin = _typing.get_origin(ann)
    if origin and isinstance(origin, type) and issubclass(origin, relay.Connection):
        args = _typing.get_args(ann)
        if args:
            return args[0]
    if isinstance(ann, type) and hasattr(ann, "_node_type"):
        return ann._node_type
    # A connection of the app's own: class PostPage(ORMListConnection[PostNode]).
    for base in getattr(ann, "__orig_bases__", ()) if isinstance(ann, type) else ():
        node_type = _extract_connection_node(base)
        if node_type is not None and not isinstance(node_type, _typing.TypeVar):
            return node_type
    return None


def _own_connection_type(graphql_type: Any) -> bool:
    """True when *graphql_type* is a connection class the app declared itself.

    It may add fields of its own, so it is kept rather than replaced by the
    connection type the library builds for the node.
    """
    from strawberry_orm.relay.connection import ORMConnection, ORMListConnection

    ann = _unwrap_optional_annotation(graphql_type)
    origin = _typing.get_origin(ann) or ann
    return (
        isinstance(origin, type)
        and origin
        not in (
            relay.Connection,
            relay.ListConnection,
            ORMConnection,
            ORMListConnection,
        )
        and "_node_type" not in vars(origin)
    )


def _extract_output_type(ann: Any) -> Any:
    return _extract_list_element(ann) or _extract_connection_node(ann)


def _resolve_orm_metadata(
    ann: Any,
    *,
    filters: Any | None = None,
    order: Any | None = None,
) -> tuple[type | None, Any | None, Any | None, Any | None, Any | None]:
    """Return ``(model, filter_type, order_type, group_type, aggregate_type)``."""
    if filters is not None or order is not None:
        return _infer_model_from_types(filters, order), filters, order, None, None

    output_type = _extract_output_type(ann)
    if output_type is None:
        return None, None, None, None, None

    model = getattr(output_type, "__orm_model__", None)
    if model is None:
        return None, None, None, None, None

    return (
        model,
        getattr(output_type, "__orm_filter__", None),
        getattr(output_type, "__orm_order__", None),
        getattr(output_type, "__orm_group__", None),
        getattr(output_type, "__orm_aggregate__", None),
    )


def _scope_then_filter(
    backend: Backend, query: Any, model: type, info: Any, filter: Any
) -> Any:
    """*query* under *model*'s ``scope_rows``, then the client's *filter*.

    Scoped first, so a database that evaluates conditions in the order written
    never runs a client's condition, a regex say, on a row the scope hides.
    """
    from strawberry_orm.lazy_resolution import narrowed_from

    query = backend.apply_type_scope(query, model, info)
    if filter is None:
        return query
    return narrowed_from(query, backend.apply_filters(query, filter, model, info=info))


def _ordered(backend: Backend, query: Any, model: type, info: Any, order: Any) -> Any:
    from strawberry_orm.lazy_resolution import narrowed_from

    if order is None:
        return query
    return narrowed_from(query, backend.apply_ordering(query, order, model, info=info))


def _make_query_resolver(
    backend: Backend,
    model: type,
    filter_type: Any,
    order_type: Any,
    group_type: Any = None,
    *,
    limit: int | None = None,
) -> Any:
    """Build a resolver function with the correct parameter signature so
    Strawberry exposes ``filter``, ``order``, and optionally ``groupBy``
    as GraphQL arguments.

    With *limit*, the query is cut to that many rows once it is filtered,
    ordered and scoped, as a list field's ``default_query_limit``; a
    connection cuts each page itself."""

    info_type = strawberry.types.Info

    def read(info: Any, filter: Any = None, order: Any = None) -> Any:
        query = backend.get_default_queryset(model, limited=False)
        query = _scope_then_filter(backend, query, model, info, filter)
        query = _ordered(backend, query, model, info, order)
        if limit is None:
            return query
        return backend.apply_page(query, 0, limit)

    if group_type:

        def resolver(
            self: Any,
            info: Any,
            filter: Any = None,
            order: Any = None,
            group_by: Any = None,
        ) -> Any:
            return read(info, filter, order)

        annotations: dict[str, Any] = {"info": info_type}
        if filter_type:
            annotations["filter"] = filter_type | None
        if order_type:
            annotations["order"] = list[order_type] | None
        annotations["group_by"] = list[group_type] | None
        resolver.__annotations__ = annotations
        # A type may group without filtering or ordering, and Strawberry
        # refuses a parameter it has no annotation for.
        parameters = signature(resolver).parameters.values()
        resolver.__signature__ = signature(resolver).replace(  # type: ignore[attr-defined]
            parameters=[p for p in parameters if p.name in {"self", *annotations}]
        )
    elif filter_type and order_type:

        def resolver(
            self: Any, info: Any, filter: Any = None, order: Any = None
        ) -> Any:
            return read(info, filter, order)

        resolver.__annotations__ = {
            "info": info_type,
            "filter": filter_type | None,
            "order": list[order_type] | None,
        }
    elif filter_type:

        def resolver(self: Any, info: Any, filter: Any = None) -> Any:
            return read(info, filter)

        resolver.__annotations__ = {
            "info": info_type,
            "filter": filter_type | None,
        }
    elif order_type:

        def resolver(self: Any, info: Any, order: Any = None) -> Any:
            return read(info, order=order)

        resolver.__annotations__ = {
            "info": info_type,
            "order": list[order_type] | None,
        }
    else:

        def resolver(self: Any, info: Any) -> Any:
            return read(info)

        resolver.__annotations__ = {"info": info_type}

    wrap = getattr(backend, "wrap_async_safe", None)
    if wrap is not None:
        resolver = wrap(resolver, materialize=False)
    return resolver


class _AutoFilterOrderExtension(FieldExtension):
    def __init__(
        self,
        backend: Backend,
        *,
        filters: Any | None = None,
        order: Any | None = None,
        group: Any | None = None,
        forward_inputs: bool = True,
        limit: int | None = None,
        pages: bool = False,
    ) -> None:
        self._backend = backend
        self._filters = filters
        self._order = order
        self._group = group
        self._forward_inputs = forward_inputs
        self._limit = limit
        self._pages = pages
        self._model: type | None = None
        self._output_type: Any | None = None
        self._resolver_accepts_filter = False
        self._resolver_accepts_order = False
        self._is_configured = False

    def _configure(self, field: Any) -> None:
        if self._is_configured:
            return

        annotation = getattr(field.type_annotation, "annotation", None)
        self._output_type = _extract_output_type(annotation)
        self._model, inferred_filter, inferred_order, inferred_group, _inferred_agg = (
            _resolve_orm_metadata(
                annotation,
                filters=self._filters,
                order=self._order,
            )
        )
        if self._filters is None:
            self._filters = inferred_filter
        if self._order is None:
            self._order = inferred_order
        if self._group is None:
            self._group = inferred_group

        params = ()
        if field.base_resolver is not None and self._forward_inputs:
            params = field.base_resolver.signature.parameters.values()

        self._resolver_accepts_filter = any(
            p.name == "filter" or p.kind == Parameter.VAR_KEYWORD for p in params
        )
        self._resolver_accepts_order = any(
            p.name == "order" or p.kind == Parameter.VAR_KEYWORD for p in params
        )
        self._is_configured = True

    def apply(self, field: Any) -> None:
        self._configure(field)

        existing = {arg.python_name for arg in field.arguments}
        if self._filters is not None and "filter" not in existing:
            field.arguments.append(
                StrawberryArgument(
                    python_name="filter",
                    graphql_name=None,
                    type_annotation=StrawberryAnnotation(self._filters | None),
                    default=None,
                )
            )

        if self._order is not None and "order" not in existing:
            field.arguments.append(
                StrawberryArgument(
                    python_name="order",
                    graphql_name=None,
                    type_annotation=StrawberryAnnotation(list[self._order] | None),
                    default=None,
                )
            )

        if self._group is not None and "group_by" not in existing:
            field.arguments.append(
                StrawberryArgument(
                    python_name="group_by",
                    graphql_name="groupBy",
                    type_annotation=StrawberryAnnotation(list[self._group] | None),
                    default=None,
                )
            )

    def _resolver_kwargs(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        forwarded = dict(kwargs)
        if not self._resolver_accepts_filter:
            forwarded.pop("filter", None)
        if not self._resolver_accepts_order:
            forwarded.pop("order", None)
        forwarded.pop("group_by", None)
        return forwarded

    def _defer_query_materialization(self, info: Any) -> bool:
        """Leave query objects for OptimizerExtension when the schema has one,
        and for a connection that can tell which backend reads its page."""
        from strawberry_orm.optimizer.extension import schema_includes_optimizer
        from strawberry_orm.relay.connection import (
            _orm_backend_from_info,
            connection_states,
        )

        if schema_includes_optimizer(info):
            return True
        return self._pages and (
            connection_states(info) is not None
            or _orm_backend_from_info(info) is not None
        )

    def _limit_for(self, source: Any) -> int | None:
        """The rows a list read for *source* is cut to: none for a parent row,
        whose relation list returns all of its visible rows."""
        if self._limit is None or self._backend.is_model_instance(source):
            return None
        return self._limit

    def _cut(self, query: Any, limit: int | None) -> Any:
        if limit is None:
            return query
        page = self._backend.apply_page(query, 0, limit)
        return query if page is None else page

    def _stash_context(
        self,
        info: Any,
        base_query: Any,
        *,
        group_by: Any = None,
        order: Any = None,
    ) -> None:
        """Stash the filtered (pre-pagination) query and backend on context.

        Aggregates and groups are computed from this query rather than from the
        rows that were fetched, so the type's row scoping has to be applied
        here. The optimizer applies it on the read path, which runs later.
        """
        from strawberry_orm.relay.connection import (
            ConnectionState,
            connection_states,
            stash_state,
        )

        if connection_states(info) is None:
            return
        base_query = self._backend.apply_type_scope(base_query, self._model, info)
        stash_state(
            info,
            ConnectionState(
                backend=self._backend,
                base_query=base_query,
                group_by=group_by,
                order=order,
            ),
        )

    def _run_filter_work(
        self,
        result: Any,
        info: Any,
        *,
        filter: Any = None,
        order: Any = None,
        group_by: Any = None,
        limit: int | None = None,
    ) -> Any:
        if self._model is not None and self._backend.is_query_object(result):
            result = _scope_then_filter(
                self._backend, result, self._model, info, filter
            )
            self._stash_context(info, result, group_by=group_by, order=order)
            result = _ordered(self._backend, result, self._model, info, order)
            result = self._cut(result, limit)
            if not self._defer_query_materialization(info):
                result = self._backend.materialize_query(result, info)

        return result

    def _apply(
        self,
        result: Any,
        info: Any,
        *,
        filter: Any = None,
        order: Any = None,
        group_by: Any = None,
        limit: int | None = None,
    ) -> Any:
        if self._model is not None and self._backend.is_query_object(result):
            if in_async_context():
                return run_orm_work_blocking(
                    self._run_filter_work,
                    result,
                    info,
                    filter=filter,
                    order=order,
                    group_by=group_by,
                    limit=limit,
                )

            result = _scope_then_filter(
                self._backend, result, self._model, info, filter
            )
            self._stash_context(info, result, group_by=group_by, order=order)
            result = _ordered(self._backend, result, self._model, info, order)
            result = self._cut(result, limit)
            if not self._defer_query_materialization(info):
                result = self._backend.materialize_query(result, info)

        return result

    def _cast_result(self, result: Any) -> Any:
        if self._output_type is None:
            return result
        if isinstance(result, (list, tuple)):
            cast = [strawberry_cast(self._output_type, item) for item in result]
            # A windowed page carries its parent's real total, which counting
            # the page cannot recover: the window kept only the page.
            carried = getattr(result, "orm_total_count", None)
            if carried is not None:
                from strawberry_orm.relay.connection import PreslicedRows

                return PreslicedRows(cast, carried, getattr(result, "orm_offset", 0))
            return cast
        return result

    async def _resolve_awaitable_result(self, result: Any) -> Any:
        return self._cast_result(await await_maybe(result))

    def resolve(
        self,
        next_: SyncExtensionResolver,
        source: Any,
        info: Any,
        **kwargs: Any,
    ) -> Any:
        result = next_(source, info, **self._resolver_kwargs(kwargs))
        limit = self._limit_for(source)
        if in_async_context() and not self._defer_query_materialization(info):
            # Under async execution a sync field still resolves on the event
            # loop: rows waited on here would hold the loop up while they load.
            return self._resolve_on_the_loop(result, info, kwargs, limit)
        if isawaitable(result) and not self._is_query(result):
            # An async-safe Django resolver hands its query back from a worker
            # thread. Filtered and stashed only once it is a query, or the
            # connection has nothing to aggregate or group.
            result = await_maybe_blocking(result)
        result = self._apply(
            result,
            info,
            filter=kwargs.get("filter"),
            order=kwargs.get("order"),
            group_by=kwargs.get("group_by"),
            limit=limit,
        )
        if isawaitable(result) and not self._is_query(result):
            result = await_maybe_blocking(result)
        return self._cast_result(result)

    def _is_query(self, result: Any) -> bool:
        return self._model is not None and self._backend.is_query_object(result)

    async def resolve_async(
        self,
        next_: AsyncExtensionResolver,
        source: Any,
        info: Any,
        **kwargs: Any,
    ) -> Any:
        result = next_(source, info, **self._resolver_kwargs(kwargs))
        if isawaitable(result):
            result = await await_maybe(result)
        return await self._filtered_async(result, info, kwargs, self._limit_for(source))

    async def _resolve_on_the_loop(
        self, result: Any, info: Any, kwargs: dict[str, Any], limit: int | None
    ) -> Any:
        if isawaitable(result) and not self._is_query(result):
            result = await result
        return await self._filtered_async(result, info, kwargs, limit)

    async def _filtered_async(
        self, result: Any, info: Any, kwargs: dict[str, Any], limit: int | None
    ) -> Any:
        if self._model is not None and self._backend.is_query_object(result):
            materialize = self._backend.materialize_query
            if iscoroutinefunction(materialize):
                result = _scope_then_filter(
                    self._backend, result, self._model, info, kwargs.get("filter")
                )
                self._stash_context(
                    info,
                    result,
                    group_by=kwargs.get("group_by"),
                    order=kwargs.get("order"),
                )
                result = _ordered(
                    self._backend, result, self._model, info, kwargs.get("order")
                )
                result = self._cut(result, limit)
                if not self._defer_query_materialization(info):
                    result = await materialize(result, info)
                return self._cast_result(result)

            result = await await_maybe(
                run_orm_work(
                    partial(
                        self._run_filter_work,
                        result,
                        info,
                        filter=kwargs.get("filter"),
                        order=kwargs.get("order"),
                        group_by=kwargs.get("group_by"),
                        limit=limit,
                    ),
                    thread_sensitive=True,
                )
            )
            if isawaitable(result) and not self._is_query(result):
                result = await result
            return self._cast_result(result)

        result = self._apply(
            result,
            info,
            filter=kwargs.get("filter"),
            order=kwargs.get("order"),
            group_by=kwargs.get("group_by"),
            limit=limit,
        )
        if isawaitable(result):
            result = await await_maybe(result)
        return self._cast_result(result)


async def _settled(value: Any) -> Any:
    while isawaitable(value):
        value = await value
    return value


class _ReadsUsingScoped(FieldExtension):
    """Before a ``using=`` resolver reads its relations off ``self``, check them.

    Whatever loaded a relation, the resolver sees only what its scope allows:
    see :meth:`~strawberry_orm.backends._base.BaseBackend.resolve_using`.
    """

    def __init__(self, backend: Backend, using: list[str]) -> None:
        self._backend = backend
        self._using = using

    def resolve(
        self, next_: SyncExtensionResolver, source: Any, info: Any, **kwargs: Any
    ) -> Any:
        result = self._backend.resolve_using(
            source, self._using, info, partial(next_, source, info, **kwargs)
        )
        return _settled(result) if isawaitable(result) else result

    async def resolve_async(
        self, next_: AsyncExtensionResolver, source: Any, info: Any, **kwargs: Any
    ) -> Any:
        return await _settled(
            self._backend.resolve_using(
                source, self._using, info, partial(next_, source, info, **kwargs)
            )
        )


class FieldFactory:
    """The ways to declare a field on an ``@orm.type`` class.

    The name says when your code runs, and therefore what it receives:

    ``eager``     nothing, or ``(query, info)`` once while the prefetch is built.
    ``lazy``      ``(self, info)``, once per parent row, returning rows.
    ``computed``  ``(self, info)``, once per parent row, returning a value.

    ``auto``, ``scoped`` and ``custom`` are deprecated aliases.
    """

    def __init__(self, backend: Any) -> None:
        self._backend = backend

    # -- Named forms ---------------------------------------------------------

    def eager(
        self,
        fn: Callable[..., Any] | None = None,
        *,
        on: str | None = None,
        scope: Callable[..., Any] | None = None,
        filters: Any | None = None,
        order: Any | None = None,
        disable_optimization: bool = False,
        permission_classes: list[type] | None = None,
        description: str | None = None,
        deprecation_reason: str | None = None,
        tags: str | Iterable[str] | None = None,
        metadata: Mapping[Any, Any] | None = None,
    ) -> Any:
        """A field the library resolves: one query for the whole result set.

        Bare, it writes the query itself. Handed a ``(query, info)`` callable -
        by keyword as ``scope=``, or as a decorator - that callable narrows
        which rows load. Either way nothing here sees a parent row, which is
        exactly what lets one query serve every parent.

        By default the field is served by the relation of the same name. Pass
        ``on=`` to serve it from a differently named one, which is also how a
        relation gets more than one view of itself:

            recent: list[PostType] = orm.field.eager(on="posts", scope=...)

        There is no ``using=`` here. That hint exists to disclose relations the
        optimizer cannot see being read, and nothing about an eager field is
        hidden from it: the query is either written by the library from the
        selection set, or returned by your scope for the ORM to read. A
        resolver needing ``self`` belongs on :meth:`lazy`, which does take it.

        ``tags`` names the schemas the field belongs to (see
        :meth:`StrawberryORM.schema`); ``metadata`` is Strawberry field metadata.
        Every field and connection helper takes both.
        """
        merged = field_metadata(metadata, tags)
        supplied = fn if fn is not None else scope
        if supplied is not None or any([on, disable_optimization, permission_classes]):
            if supplied is not None:
                check_scope_signature(supplied)
            return FieldDefinition(
                scope=supplied,
                on=on,
                disable_optimization=disable_optimization,
                permission_classes=permission_classes,
                description=description,
                declared_type=(
                    _return_annotation(supplied) if supplied is not None else None
                ),
                metadata=merged,
                filters=filters,
                order=order,
                deprecation_reason=deprecation_reason,
            )
        return _AutoField(
            self._backend,
            description=description,
            deprecation_reason=deprecation_reason,
            filters=filters,
            order=order,
            metadata=merged,
        )

    def lazy(
        self,
        fn: Callable[..., Any] | None = None,
        *,
        using: list[str] | None = None,
        filters: Any | None = None,
        order: Any | None = None,
        description: str | None = None,
        deprecation_reason: str | None = None,
        tags: str | Iterable[str] | None = None,
        metadata: Mapping[Any, Any] | None = None,
    ) -> Any:
        """A field you resolve yourself, once per parent row, receiving ``self``.

        The optimizer cannot see inside your resolver, so name the relations it
        reads with ``using=[...]`` and they are loaded alongside the parent
        instead of one round trip per row.
        """
        merged = field_metadata(metadata, tags)

        def _build(resolver: Callable[..., Any]) -> Any:
            check_resolver_signature(resolver, "lazy")
            if filters is not None or order is not None:
                field = _AutoField(
                    self._backend,
                    description=description,
                    deprecation_reason=deprecation_reason,
                    filters=filters,
                    order=order,
                    metadata=merged,
                )(resolver)
            else:
                field = self._resolver_field(
                    resolver,
                    description=description,
                    deprecation_reason=deprecation_reason,
                    metadata=merged,
                )
            if using:
                field._orm_computed_hints = FieldHints(  # type: ignore[attr-defined]
                    using=list(using),
                )
                field.extensions.append(_ReadsUsingScoped(self._backend, list(using)))
            return field

        return _build(fn) if fn is not None else _build

    def auto(
        self,
        *,
        filters: Any | None = None,
        order: Any | None = None,
        using: list[str] | None = None,
        scope: Callable[..., Any] | None = None,
        disable_optimization: bool = False,
        permission_classes: list[type] | None = None,
        description: str | None = None,
        deprecation_reason: str | None = None,
    ) -> Any:
        """Deprecated alias for :meth:`eager`."""
        if scope is not None:
            check_scope_signature(scope)
        if any([using, scope, disable_optimization, permission_classes]):
            return FieldDefinition(
                using=using,
                scope=scope,
                disable_optimization=disable_optimization,
                permission_classes=permission_classes,
                description=description,
                filters=filters,
                order=order,
                deprecation_reason=deprecation_reason,
            )
        return _AutoField(
            self._backend,
            description=description,
            deprecation_reason=deprecation_reason,
            filters=filters,
            order=order,
        )

    def scoped(
        self,
        fn: Callable[..., Any] | None = None,
        *,
        using: list[str] | None = None,
        description: str | None = None,
    ) -> Any:
        """Deprecated alias for :meth:`eager` given a ``(query, info)`` callable."""

        def _build(scope: Callable[..., Any]) -> FieldDefinition:
            check_scope_signature(scope)
            return FieldDefinition(
                using=using,
                scope=scope,
                description=description,
                declared_type=_return_annotation(scope),
            )

        return _build(fn) if fn is not None else _build

    def custom(
        self,
        fn: Callable[..., Any] | None = None,
        *,
        filters: Any | None = None,
        order: Any | None = None,
        description: str | None = None,
        deprecation_reason: str | None = None,
    ) -> Any:
        """Deprecated alias for :meth:`lazy`."""

        def _build(resolver: Callable[..., Any]) -> Any:
            check_resolver_signature(resolver, "custom")
            if filters is not None or order is not None:
                # _AutoField wraps a supplied resolver with the filter/order
                # arguments rather than generating one.
                return _AutoField(
                    self._backend,
                    description=description,
                    deprecation_reason=deprecation_reason,
                    filters=filters,
                    order=order,
                )(resolver)
            return self._resolver_field(
                resolver,
                description=description,
                deprecation_reason=deprecation_reason,
            )

        return _build(fn) if fn is not None else _build

    def computed(
        self,
        fn: Callable[..., Any] | None = None,
        *,
        using: list[str] | None = None,
        description: str | None = None,
        deprecation_reason: str | None = None,
        tags: str | Iterable[str] | None = None,
        metadata: Mapping[Any, Any] | None = None,
    ) -> Any:
        """Declare a computed value and the relations it reads.

        ``using`` names relations the resolver touches, starting from the
        field's own model (``"author.posts"`` walks two), so the optimizer
        eager-loads them alongside the parent query instead of taking a lazy
        load per row::

            @orm.type(Post)
            class PostType:
                @orm.field.computed(using=["author"])
                def byline(self, info) -> str:
                    return f"by {self.author.name}"
        """

        merged = field_metadata(metadata, tags)

        def _build(resolver: Callable[..., Any]) -> Any:
            field = self._resolver_field(
                resolver,
                description=description,
                deprecation_reason=deprecation_reason,
                metadata=merged,
            )
            field._orm_computed_hints = FieldHints(  # type: ignore[attr-defined]
                using=list(using) if using else None,
            )
            if using:
                field.extensions.append(_ReadsUsingScoped(self._backend, list(using)))
            return field

        return _build(fn) if fn is not None else _build

    # -- Shared --------------------------------------------------------------

    def _resolver_field(
        self,
        fn: Callable[..., Any],
        *,
        description: str | None = None,
        deprecation_reason: str | None = None,
        metadata: Mapping[Any, Any] | None = None,
    ) -> Any:
        fn = converting_resolver(self._backend, fn)
        wrap = getattr(self._backend, "wrap_async_safe", None)
        return strawberry.field(
            resolver=wrap(fn) if wrap is not None else fn,
            description=description,
            deprecation_reason=deprecation_reason,
            metadata=metadata,
        )


def _return_annotation(fn: Callable[..., Any]) -> Any:
    """The decorated form declares the field type here; the inline form does not."""
    return getattr(fn, "__annotations__", {}).get("return")


class _AutoField:
    """Descriptor returned by ``orm.field()`` that auto-detects ``filter``
    and ``order`` from the return-type's ``__orm_filter__`` /
    ``__orm_order__`` attributes at class-creation time on
    ``__set_name__``.

    This mirrors the strawberry-django pattern where filters declared on
    the *type* are automatically inherited by every field that returns
    that type.
    """

    _orm_auto_field = True

    def __init__(
        self,
        backend: Backend,
        description: str | None = None,
        deprecation_reason: str | None = None,
        *,
        filters: Any | None = None,
        order: Any | None = None,
        metadata: Mapping[Any, Any] | None = None,
    ) -> None:
        self._backend = backend
        self._description = description
        self._deprecation_reason = deprecation_reason
        self._filters = filters
        self._order = order
        #: Read by ``@orm.type`` when this stands in for a model attribute.
        self.metadata = metadata

    def __set_name__(self, owner: type, name: str) -> None:
        ann = getattr(owner, "__annotations__", {}).get(name)
        if ann is None:
            return

        model, f_type, o_type, g_type, _a_type = _resolve_orm_metadata(
            ann,
            filters=self._filters,
            order=self._order,
        )
        if model is None:
            ann = look_up_names(owner, ann)
            model, f_type, o_type, g_type, _a_type = _resolve_orm_metadata(
                ann,
                filters=self._filters,
                order=self._order,
            )
            if model is None:
                return
            owner.__annotations__[name] = ann

        resolver = _make_query_resolver(
            self._backend,
            model,
            f_type,
            o_type,
            g_type,
            limit=getattr(self._backend, "_default_query_limit", None),
        )
        field = strawberry.field(
            resolver=resolver,
            description=self._description,
            deprecation_reason=self._deprecation_reason,
            metadata=self.metadata,
        )
        field._orm_auto_field = True  # type: ignore[attr-defined]
        field._orm_reads_as_is = True  # type: ignore[attr-defined]
        field._orm_returns_rows = True  # type: ignore[attr-defined]
        # On an @orm.type this field is replaced by the relation's own, which
        # takes what was declared from here.
        field._orm_declaration = self  # type: ignore[attr-defined]
        setattr(owner, name, field)

    def __call__(self, resolver: Callable[..., Any]) -> Any:
        field = strawberry.field(
            resolver=converting_resolver(self._backend, resolver),
            description=self._description,
            deprecation_reason=self._deprecation_reason,
            metadata=self.metadata,
            extensions=[
                _AutoFilterOrderExtension(
                    self._backend,
                    filters=self._filters,
                    order=self._order,
                    limit=getattr(self._backend, "_default_query_limit", None),
                )
            ],
        )
        field._orm_returns_rows = True  # type: ignore[attr-defined]
        return field


def _is_forward_reference(node_type: Any) -> bool:
    """True when the node type is still a name rather than a class.

    A module that declares a connection above the type it names can only refer
    to it by name, and a concrete connection subclass cannot be built around a
    name. The parameterized annotation is left for Strawberry to resolve once
    the module finishes; ``ORMConnectionExtension.apply`` then builds the
    connection type for the node it names.
    """
    return isinstance(node_type, str) or hasattr(node_type, "__forward_arg__")


class _AutoConnection:
    _orm_auto_field = True

    _KWARGS = frozenset(
        {
            "name",
            "description",
            "deprecation_reason",
            "extensions",
            "max_results",
            "scope",
            "tags",
            "metadata",
        }
    )

    def __init__(
        self,
        backend: Backend,
        graphql_type: Any | None,
        *,
        resolver: Callable[..., Any] | None = None,
        **kwargs: Any,
    ) -> None:
        unknown = sorted(set(kwargs) - self._KWARGS)
        if unknown:
            raise TypeError(
                f"orm.connection() got unexpected keyword argument(s) "
                f"{', '.join(unknown)}. Accepted: "
                f"{', '.join(sorted(self._KWARGS))}."
            )
        scope = kwargs.get("scope")
        if scope is not None:
            check_scope_signature(scope)
        kwargs["metadata"] = field_metadata(
            kwargs.pop("metadata", None), kwargs.pop("tags", None)
        )
        self._backend = backend
        self._graphql_type = graphql_type
        self._resolver = resolver
        self._kwargs = kwargs

    @property
    def scope(self) -> Any:
        """The ``scope=`` narrowing this connection's rows, if one was given."""
        return self._kwargs.get("scope")

    def __set_name__(self, owner: type, name: str) -> None:
        graphql_type = self._graphql_type or getattr(owner, "__annotations__", {}).get(
            name
        )
        if graphql_type is None:
            return
        self._resolved_type = graphql_type
        field = self._build_field(graphql_type, self._resolver)
        if field is None:
            graphql_type = look_up_names(owner, graphql_type)
            field = self._build_field(graphql_type, self._resolver)
            if field is None:
                return
            self._resolved_type = owner.__annotations__[name] = graphql_type
        if self._resolver is None:
            # __set_name__ runs before @orm.type knows the model, so a
            # connection over a relation cannot be built yet. Carry the
            # declaration through for the type loop to finish. A supplied
            # resolver needs no rebuilding, and @orm.type removes an auto
            # field it does not rebuild, so only this one is marked.
            field._orm_auto_field = True  # type: ignore[attr-defined]
            field._orm_pending_connection = self  # type: ignore[attr-defined]
        setattr(owner, name, field)

    def __call__(self, resolver: Callable[..., Any]) -> Any:
        """Decorator form: you return the rows, the library builds the field."""
        return self._build_field(self._graphql_type, resolver)

    def rebuild_for_relation(self, resolver: Callable[..., Any]) -> Any:
        """Rebuild this connection around a resolver that follows the parent."""
        graphql_type = getattr(self, "_resolved_type", None) or self._graphql_type
        node_type = (
            _extract_connection_node(graphql_type) if graphql_type is not None else None
        )
        # Relay checks the resolver's annotation rather than the field's, so it
        # has to say it returns the nodes.
        resolver.__annotations__ = {
            "info": strawberry.types.Info,
            "return": list[node_type] if node_type is not None else Any,
        }
        return self._build_field(graphql_type, resolver)

    def _build_field(
        self, graphql_type: Any, resolver: Callable[..., Any] | None
    ) -> Any:
        """Assemble the connection field, generating a resolver only if none given.

        Both entry points come through here so a supplied resolver still gets
        the generated arguments and the grouped connection type.
        """
        model, filter_type, order_type, group_type, aggregate_type = (
            _resolve_orm_metadata(graphql_type)
            if graphql_type is not None
            else (None,) * 5
        )
        # Nothing to generate from and nothing supplied: leave the attribute be.
        if model is None and resolver is None:
            return None

        node_type = (
            _extract_connection_node(graphql_type) if graphql_type is not None else None
        )

        if group_type is not None and model is not None:
            graphql_type = _build_grouped_connection(
                self._backend,
                graphql_type,
                model,
                group_type,
                order_type,
                aggregate_type=aggregate_type,
            )
        elif (
            node_type is not None
            and not _is_forward_reference(node_type)
            and not _own_connection_type(graphql_type)
        ):
            from strawberry_orm.relay.connection import connection_type_for_node

            graphql_type = connection_type_for_node(node_type)

        generated_resolver = resolver is None and model is not None
        if resolver is not None:
            resolver = converting_resolver(self._backend, resolver)
        elif model is not None:
            resolver = _make_query_resolver(
                self._backend, model, filter_type, order_type, group_type
            )
            scope = self._kwargs.get("scope")
            if scope is not None:
                generated = resolver

                @wraps(generated)
                def resolver(*args: Any, **kw: Any) -> Any:  # noqa: F811
                    info = kw.get("info") or next(
                        (a for a in args if hasattr(a, "context")), None
                    )
                    return self._backend.call_row_scope(
                        scope, generated(*args, **kw), info
                    )

                keep_annotations(resolver, generated)

            if node_type is not None:
                # inspect.signature follows __wrapped__, so every function in
                # the chain has to carry the return type, not just the outermost.
                # Assign rather than mutate: from 3.14 a wrapper and the
                # function it wraps no longer share one annotations dict.
                return_ann = list[node_type]
                target: Any = resolver
                while target is not None:
                    target.__annotations__ = {
                        **target.__annotations__,
                        "return": return_ann,
                    }
                    # One that takes only some arguments carries its own signature.
                    fixed = vars(target).get("__signature__")
                    if fixed is not None:
                        target.__signature__ = fixed.replace(
                            return_annotation=return_ann
                        )
                    target = getattr(target, "__wrapped__", None)

        # On a backend that materializes asynchronously the field has to be
        # async, or the connection machinery takes its sync path and ends up
        # holding un-awaited coroutines. Supplied resolvers get the same
        # treatment as generated ones so both reach the same code path.
        if iscoroutinefunction(
            getattr(self._backend, "materialize_query", None)
        ) and not iscoroutinefunction(resolver):
            sync_resolver = resolver

            @wraps(sync_resolver)
            async def resolver(*args: Any, **kwargs: Any) -> Any:  # noqa: F811
                return sync_resolver(*args, **kwargs)

            keep_annotations(resolver, sync_resolver)

        extensions = list(self._kwargs.get("extensions") or [])
        extensions.append(
            _AutoFilterOrderExtension(
                self._backend,
                filters=filter_type,
                order=order_type,
                group=group_type,
                # The extension filters and orders the generated resolver's
                # query itself; handing it the inputs as well applies them twice.
                forward_inputs=not generated_resolver,
                pages=True,
            )
        )
        field = relay.connection(
            graphql_type,
            resolver=resolver,
            name=self._kwargs.get("name"),
            description=self._kwargs.get("description"),
            deprecation_reason=self._kwargs.get("deprecation_reason"),
            extensions=extensions,
            max_results=self._kwargs.get("max_results"),
            metadata=self._kwargs["metadata"],
        )
        from strawberry_orm.relay.connection import _use_orm_connection_extension

        _use_orm_connection_extension(field)
        field._orm_connection = True  # type: ignore[attr-defined]
        return field


class ConnectionFactory:
    """Relay connections, split the same way fields are.

    The dividing line is whether your callable receives the parent row. One
    that does not leaves the library free to cover every parent in a single
    query; one that does forecloses that, however capable the backend is.

    Calling the factory directly is the pre-namespace spelling and still
    works: ``orm.connection()``, ``orm.connection(SomeConnection)``.
    """

    def __init__(self, backend: Any) -> None:
        self._backend = backend

    def __call__(
        self,
        graphql_type: Any | None = None,
        *,
        resolver: Callable[..., Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        return _AutoConnection(self._backend, graphql_type, resolver=resolver, **kwargs)

    def eager(
        self,
        graphql_type: Any | None = None,
        *,
        scope: Callable[..., Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        """A connection the library builds, optionally narrowed by a scope.

        The scope takes ``(query, info)`` and never sees a parent row, which is
        what lets one query serve every parent. As with ``orm.field.eager``
        there is no ``using=``: nothing here is opaque to the optimizer.
        """
        return _AutoConnection(
            self._backend,
            graphql_type,
            resolver=None,
            scope=scope,
            **kwargs,
        )

    def lazy(
        self,
        graphql_type: Any | None = None,
        *,
        resolver: Callable[..., Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        """A connection you resolve yourself, once per parent row.

        Your resolver receives ``self`` and returns a query; the library still
        supplies the generated arguments, the connection type, and pagination.
        """
        if resolver is not None:
            check_resolver_signature(resolver, "connection.lazy")
        conn = _AutoConnection(self._backend, graphql_type, resolver=resolver, **kwargs)
        conn._require_resolver = True
        return conn


def _refuse_unbuilt(reached: Iterable[Any]) -> None:
    """Refuse an ``orm.field.eager()`` or ``orm.connection`` left unbuilt.

    Each is built from the model behind the type its annotation names, as its
    class is created. One that could not be is still a placeholder, which
    Strawberry would serve as a plain attribute.
    """
    for origin in reached:
        for name, value in vars(origin).items():
            if isinstance(value, (_AutoField, _AutoConnection)):
                annotation = vars(origin).get("__annotations__", {}).get(name)
                raise ValueError(
                    f"{origin.__name__}.{name}: the library builds this field "
                    f"from the @orm.type its annotation names, and "
                    f"{annotation!r} names none declared before "
                    f"{origin.__name__}. Declare that type first, or resolve "
                    f"the field yourself with orm.field.lazy."
                )


def _grouped_type_names(connection_type: Any) -> tuple[str, str]:
    """The name of a grouped connection over *connection_type*, the app's own,
    and the prefix of the types beside it.

    They are named after it rather than the model, so that two node types over
    one model, each with a connection type of its own, can be told apart.
    """
    from strawberry.schema.name_converter import NameConverter
    from strawberry.types.base import get_object_definition

    own = StrawberryAnnotation(_unwrap_optional_annotation(connection_type)).resolve()
    name = NameConverter().from_object(get_object_definition(own, strict=True))
    return name, name.removesuffix("Connection")


def _build_grouped_connection(
    backend: Backend,
    connection_type: Any,
    model: type,
    group_type: Any,
    order_type: Any | None,
    *,
    aggregate_type: Any | None = None,
) -> Any:
    """Dynamically generate connection/page-info/group types with aggregation.

    Returns a new connection type that extends the original with
    ``aggregates``, ``groups``, and an extended ``PageInfo``.
    """
    import types as _types_mod

    from strawberry_orm.backends._base import AggregateMeta
    from strawberry_orm.relay.connection import (
        ORMListConnection,
        PageInfo,
        _at_the_end,
        _items_page,
        _PageRows,
        is_empty_page_at_the_end,
    )

    meta: AggregateMeta = backend._build_aggregate_types(  # type: ignore[union-attr]
        model, aggregate_type, group_type
    )
    node_type = _extract_connection_node(connection_type)
    if node_type in backend._shown_by_type:  # type: ignore[attr-defined]
        # min/max return exact values and a group key echoes one, so they
        # cover what the nodes show, like the filters beside them.
        backend._attach_to_type(model, meta, node_type)  # type: ignore[attr-defined]
    own = node_type is not None and _own_connection_type(connection_type)
    connection_name, prefix = (
        _grouped_type_names(connection_type)
        if own
        else (f"{model.__name__}Connection", model.__name__)
    )
    AggregatesType = meta.aggregates_type
    GroupKeyType = meta.group_key_type

    page_info_ns: dict[str, Any] = {
        "__annotations__": {
            "start_cursor": str | None,
            "end_cursor": str | None,
            "has_previous_page": bool,
            "has_next_page": bool,
            "aggregates": AggregatesType | None,
        },
        "aggregates": None,
    }
    ExtPageInfo = strawberry.type(
        type(f"{prefix}PageInfo", (PageInfo,), page_info_ns),
        name=f"{prefix}PageInfo",
    )

    # -- Group items connection (cursor-based pagination) --------------------

    GroupItemsConnection: Any = None
    if node_type is not None:
        from strawberry.relay import ListConnection as _ListConnection

        def _items_exec_body(ns: dict[str, Any]) -> None:
            pass

        GroupItemsConnection = _types_mod.new_class(
            f"{prefix}GroupItemsConnection",
            (_ListConnection[node_type],),  # type: ignore[misc]
            exec_body=_items_exec_body,
        )
        GroupItemsConnection = strawberry.type(
            GroupItemsConnection,
            name=f"{prefix}GroupItemsConnection",
        )

    # -- Group type ----------------------------------------------------------

    _items_conn_cls = GroupItemsConnection
    _items_node_type = node_type

    def _items_resolver(
        self: Any,
        info: strawberry.types.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
    ) -> Any:
        page, rows = _items_page(
            info,
            self._items_limits,
            first=first,
            after=after,
            last=last,
            before=before,
        )
        read = self._items_pages.get(rows, [])
        # The read started at the page, so it is handed over at its place.
        nodes = _PageRows([strawberry_cast(_items_node_type, n) for n in read], rows[0])
        if is_empty_page_at_the_end(page["first"], page["last"], before):
            return _at_the_end(
                _items_conn_cls.resolve_connection(
                    nodes, info=info, **{**page, "first": 0, "last": None}
                )
            )
        return _items_conn_cls.resolve_connection(nodes, info=info, **page)

    group_ns: dict[str, Any] = {
        "__annotations__": {
            "key": GroupKeyType,
            "aggregates": AggregatesType,
            "edge_indices": list[int],
        },
        "edge_indices": strawberry.field(default_factory=list),
    }

    if GroupItemsConnection is not None:
        _items_resolver.__annotations__["return"] = GroupItemsConnection
        items_field = strawberry.field(resolver=_items_resolver)
        # Each group's page is read from the connection's scoped query.
        items_field._orm_connection = True  # type: ignore[attr-defined]
        group_ns["items"] = items_field
        group_ns["__annotations__"]["items"] = GroupItemsConnection

    GroupType = strawberry.type(
        type(f"{prefix}Group", (), group_ns),
        name=f"{prefix}Group",
    )

    conn_ns: dict[str, Any] = {
        "__annotations__": {
            "page_info": ExtPageInfo,
            "total_count": int | None,
            "aggregates": AggregatesType | None,
            "groups": list[GroupType] | None,
        },
        "total_count": None,
        "aggregates": None,
        "groups": None,
        "_orm_aggregate_meta": meta,
        "_page_info_type": ExtPageInfo,
    }

    if node_type is not None:

        def _exec_body(ns: dict[str, Any]) -> None:
            ns.update(conn_ns)

        base = (
            _unwrap_optional_annotation(connection_type)
            if own
            else ORMListConnection[node_type]
        )
        NewConnection = _types_mod.new_class(
            connection_name,
            (base,),  # type: ignore[misc]
            exec_body=_exec_body,
        )
    else:
        NewConnection = type(connection_name, (ORMListConnection,), conn_ns)

    NewConnection = strawberry.type(NewConnection, name=connection_name)
    NewConnection._orm_aggregate_meta = meta  # type: ignore[attr-defined]
    NewConnection._page_info_type = ExtPageInfo  # type: ignore[attr-defined]
    NewConnection._node_type = node_type  # type: ignore[attr-defined]

    return NewConnection


def _is_repo(value: Any) -> bool:
    from strawberry_orm.repo import AbstractRepo

    return isinstance(value, type) and issubclass(value, AbstractRepo)


def _warn_writes_nothing(name: str) -> None:
    warnings.warn(
        f"orm.{name}() is deprecated: it builds a field with no resolver, which "
        f"writes nothing and asks no AbstractRepo. Write a @strawberry.mutation "
        f"that writes through orm.apply_upsert() or orm.apply_ref_list(), which "
        f"hold the write to the model's repo.",
        DeprecationWarning,
        stacklevel=3,
    )


class StrawberryORM:
    """Main entry point for strawberry-orm.

    Usage::

        orm = StrawberryORM.for_django()
        orm = StrawberryORM.for_sqlalchemy(
            dialect="postgresql",
            session_getter=get_session,
        )
        orm = StrawberryORM.for_tortoise()

    """

    def __init__(self) -> None:
        raise TypeError(
            "Use StrawberryORM.for_django(), StrawberryORM.for_sqlalchemy(), "
            "or StrawberryORM.for_tortoise() to create an instance."
        )

    def _configure(self, backend: BackendName, **kwargs: Any) -> None:
        from strawberry_orm.repo import AbstractRepo

        self._backend_name = backend
        repos: dict[type, type[AbstractRepo]] | None = kwargs.pop("repos", None)  # type: ignore[type-arg]
        policy = kwargs.pop("policy", None)
        if policy is not None and repos is not None:
            raise ValueError(
                "Pass either policy= or repos=, not both: a policy is a repo for "
                "every model, so one of the two would go unused. Move the "
                "policy's checks into AbstractRepo subclasses and pass repos= "
                "alone."
            )
        self._payload_policy = kwargs.pop("payload", None)
        self._backend: Backend = _create_backend(backend, **kwargs)
        # A copy: a type built from a repo registers it, and that must not
        # reach the dict the app passed, which another ORM may share.
        self._backend._repos = dict(repos or {})  # type: ignore[attr-defined]

        if policy is not None:
            from strawberry_orm.policy import _policy_to_repos

            self._backend._repos = _policy_to_repos(policy)  # type: ignore[attr-defined]

        self.mutations = MutationNamespace(self._backend)

    @classmethod
    def _construct(cls, backend: BackendName, **kwargs: Any) -> StrawberryORM:
        orm = object.__new__(cls)
        orm._configure(backend, **kwargs)
        return orm

    @classmethod
    def for_django(cls, **kwargs: Any) -> StrawberryORM:
        """Create an ORM configured for Django."""
        return cls._construct("django", **kwargs)

    @classmethod
    def for_sqlalchemy(
        cls,
        *,
        dialect: str = "postgresql",
        session_getter: Callable[..., Any] | None = None,
        **kwargs: Any,
    ) -> StrawberryORM:
        """Create an ORM configured for SQLAlchemy."""
        return cls._construct(
            "sqlalchemy",
            dialect=dialect,
            session_getter=session_getter,
            **kwargs,
        )

    @classmethod
    def for_tortoise(cls, **kwargs: Any) -> StrawberryORM:
        """Create an ORM configured for Tortoise ORM."""
        return cls._construct("tortoise", **kwargs)

    @property
    def backend(self) -> Backend:
        return self._backend

    # -- Type generation -----------------------------------------------------

    def type(self, model: type, **kwargs: Any) -> Any:
        """Build a Strawberry type over *model*.

        *model* may be an ``AbstractRepo`` subclass bound to its model, or a
        model with ``repo=``: the repo's ``scope_query`` is then the type's
        ``scope_rows`` as well, so reads and writes share one scope. See
        ``BaseBackend.type_from_repo``.
        """
        repo = kwargs.pop("repo", None)
        if repo is None and not _is_repo(model):
            return self._backend.type(model, **kwargs)
        return self._backend.type_from_repo(model, repo, **kwargs)

    def input(self, model: type, **kwargs: Any) -> Any:
        return self._backend.input(model, **kwargs)

    def partial(self, model: type, **kwargs: Any) -> Any:
        return self._backend.partial(model, **kwargs)

    def filter(self, model_or_type: type, **kwargs: Any) -> Any:
        return self._backend.filter(model_or_type, **kwargs)

    def order(self, model_or_type: type, **kwargs: Any) -> Any:
        return self._backend.order(model_or_type, **kwargs)

    def filter_type(self, model: type, **kwargs: Any) -> Any:
        return self._backend.filter_type(model, **kwargs)

    def order_type(self, model: type, **kwargs: Any) -> Any:
        return self._backend.order_type(model, **kwargs)

    def group(self, model_or_type: type, **kwargs: Any) -> Any:
        return self._backend.group(model_or_type, **kwargs)

    def group_type(self, model: type, **kwargs: Any) -> Any:
        return self._backend.group_type(model, **kwargs)

    def aggregate(self, model_or_type: type, **kwargs: Any) -> Any:
        return self._backend.aggregate(model_or_type, **kwargs)

    def aggregate_type(self, model: type, **kwargs: Any) -> Any:
        return self._backend.aggregate_type(model, **kwargs)

    # -- Fields --------------------------------------------------------------

    @cached_property
    def field(self) -> FieldFactory:
        """Field declarations: ``eager``, ``lazy`` and ``computed``."""
        return FieldFactory(self._backend)

    def node(self, **kwargs: Any) -> Any:
        metadata = field_metadata(
            kwargs.pop("metadata", None), kwargs.pop("tags", None)
        )
        if metadata is not None:
            kwargs["metadata"] = metadata
        return self._backend.node(**kwargs)

    @cached_property
    def payload(self) -> Any:
        """Resolvers that answer with ``data`` and ``errors``.

        Needs ``payload=PayloadPolicy(...)`` on the ORM; see
        :mod:`strawberry_orm.payload`.
        """
        from strawberry_orm.payload import PayloadFactory

        return PayloadFactory(self, self._payload_policy)

    @cached_property
    def connection(self) -> ConnectionFactory:
        """Relay connections: ``eager`` and ``lazy``.

        Callable itself for backwards compatibility, so ``orm.connection()``
        and ``orm.connection(SomeConnection)`` keep working.
        """
        return ConnectionFactory(self._backend)

    # -- Mutations -----------------------------------------------------------

    def create(self, input_type: type, **kwargs: Any) -> Any:
        """Deprecated: a field with no resolver, which writes nothing."""
        _warn_writes_nothing("create")
        return self._backend.create(input_type, **kwargs)

    def update(self, input_type: type, **kwargs: Any) -> Any:
        """Deprecated: a field with no resolver, which writes nothing."""
        _warn_writes_nothing("update")
        return self._backend.update(input_type, **kwargs)

    def delete(self, **kwargs: Any) -> Any:
        """Deprecated: a field with no resolver, which writes nothing."""
        _warn_writes_nothing("delete")
        return self._backend.delete(**kwargs)

    # -- Query application ----------------------------------------------------

    def apply_filters(
        self, query: Any, filter_input: Any, model: type, info: Any = None
    ) -> Any:
        return self._backend.apply_filters(query, filter_input, model, info=info)

    def apply_ordering(
        self, query: Any, order_input: Any, model: type, info: Any = None
    ) -> Any:
        return self._backend.apply_ordering(query, order_input, model, info=info)

    # -- Related list refs ---------------------------------------------------

    def ref(
        self,
        model: type,
        *,
        create: type | None = None,
        update: type | None = None,
        unlink: bool = False,
        delete: bool = False,
    ) -> type:
        return self._backend.ref(
            model, create=create, update=update, unlink=unlink, delete=delete
        )

    def apply_ref_list(
        self,
        instance: Any,
        field: str,
        refs: list[Any],
        info: Any,
        *,
        authorize: Any | None = None,
    ) -> AwaitableOrValue[None]:
        return self._backend.apply_ref_list(
            instance,
            field,
            refs,
            info,
            authorize=authorize,
        )

    def apply_upsert(
        self,
        input: Any,
        info: Any,
        *,
        authorize: Any | None = None,
    ) -> Any:
        """Find or create the row *input* describes, and apply what it nests.

        *input* is built by :meth:`MutationNamespace.upsert_node_input`. Each
        projection's ``onMatch`` decides what happens to a matched row. The
        whole write is one unit of work, so an error leaves nothing behind.
        Returns the matched or created row, or an awaitable of it where the
        backend is async.
        """
        return self._backend.apply_upsert(input, info, authorize=authorize)

    # -- Queryset overrides --------------------------------------------------

    def is_query_object(self, value: Any) -> bool:
        return self._backend.is_query_object(value)

    def get_default_queryset(self, model: type) -> Any:
        return self._backend.get_default_queryset(model)

    # -- Optimizer -----------------------------------------------------------

    def optimize(
        self, data: Any, info: Any, *, at: str | Sequence[str] | None = None
    ) -> Any:
        """Eager-load what the current selection needs from *data*.

        The optimizer normally runs on query objects returned straight from a
        resolver. Use this when that hand-off does not happen: when a resolver
        has already materialized its rows, or when the rows sit below the
        resolved field. ``data`` may be a query object, a model instance, a
        list, or anything else - values it does not recognise are returned
        untouched, so it is safe to wrap a whole payload in it.

        ``at`` re-roots the selection. A resolver returning
        ``Payload(data=post)`` passes ``at="data"``, because the relations to
        load are named under ``data``, not beside it.

        Relations are loaded onto the instances given, so scalar values held in
        memory - which may be fresher than the database, straight out of a
        mutation - are preserved. On an async backend the result is awaitable.

        Instances are checked against ``scope_rows`` first, as a query object
        is scoped before it runs: what comes back leaves out the rows the
        scope rejects, and ``None`` stands for a single rejected instance.
        """
        from strawberry_orm.optimizer.extension import (
            _mark_prepared,
            rows_in,
            scope_then_load,
        )
        from strawberry_orm.optimizer.selections import narrow_info

        if data is None or info is None:
            return data

        # This ORM's own store, not the schema's: the field hints and scopes
        # are registered here at type-declaration time, so they apply whether
        # or not the schema was built with an optimizer extension.
        store = self._backend._store
        if at is not None:
            info = narrow_info(info, at)

        if self._backend.is_query_object(data):
            rows = self._backend.apply_optimizer_hints(store, data, info)
            if isawaitable(rows):

                async def _await_rows() -> Any:
                    resolved = await rows
                    _mark_prepared(resolved)
                    return resolved

                return _await_rows()
            _mark_prepared(rows)
            return rows

        if self._backend.is_model_instance(data):
            instances = [data]
        elif isinstance(data, list):
            instances = [
                item for item in rows_in(data) if self._backend.is_model_instance(item)
            ]
            if not instances:
                return data
        else:
            return data

        # Only what was kept and loaded is marked, so the optimizer's automatic
        # pass does not repeat the work, is not suppressed when this call loaded
        # nothing, and still drops a rejected row the resolver returns anyway.
        return scope_then_load(self._backend, store, data, instances, info)

    def optimizer_extension(self, **kwargs: Any) -> type[SchemaExtension]:
        return self._backend.optimizer_extension(**kwargs)

    def schema(
        self,
        *,
        optimizer: bool | None = None,
        tags: str | Iterable[str] | None = None,
        schema_class: type[strawberry.Schema] = strawberry.Schema,
        **kwargs: Any,
    ) -> Any:
        """Create a :class:`strawberry.Schema` with the optimizer enabled by default.

        Pass ``optimizer=False`` to opt out, or set ``enable_optimizer=False`` when
        constructing the ORM instance. Additional ``extensions`` are merged after
        the optimizer unless an optimizer extension was already provided.

        ``tags`` builds the schema for those tags: it keeps every field,
        argument and input field that is untagged or carries one of them, and
        leaves out types nothing kept reaches. ``schema_class`` is the class
        built, for a ``strawberry.Schema`` subclass of your own.

        Filters, ordering, group-by and aggregates are cut to what the types
        they serve in this schema show, so a column no type here shows cannot
        be filtered on, sorted by, grouped by or aggregated.
        """
        from strawberry_orm.lazy_resolution import extensions_include_lazy_resolution
        from strawberry_orm.optimizer.extension import (
            extensions_include_optimizer,
            extensions_optimizer_index,
        )

        if optimizer is None:
            optimizer = self._backend._enable_optimizer

        extensions = list(kwargs.pop("extensions", None) or [])

        if optimizer and not extensions_include_optimizer(extensions):
            extensions.insert(0, self.optimizer_extension())

        lazy_mode = getattr(self._backend, "_lazy_resolution", "off")
        if lazy_mode != "off" and not extensions_include_lazy_resolution(extensions):
            optimizer_index = extensions_optimizer_index(extensions)
            insert_at = (optimizer_index + 1) if optimizer_index is not None else 0
            extensions.insert(insert_at, self.lazy_resolution_extension(mode=lazy_mode))

        # Index 0 is the innermost wrapper, so the batcher sees unexecuted
        # resolver output rather than rows the optimizer already materialized.
        if getattr(self._backend, "_batch_relations", False) and optimizer:
            from strawberry_orm.batching import extensions_include_batching

            if not extensions_include_batching(extensions):
                extensions.insert(0, self.batching_extension())

        # Without the optimizer nothing re-checks a list a resolver already
        # materialized, so this wrapper does. Index 0 is innermost: it has to
        # be inserted after the wrappers above, which also want that slot.
        if not optimizer and not extensions_include_optimizer(extensions):
            from strawberry_orm.optimizer.extension import (
                RowScopeExtension,
                extensions_include_row_scope,
            )

            if not extensions_include_row_scope(extensions):
                extensions.insert(0, RowScopeExtension.configure(self._backend))

        # A connection cannot go through the batcher, which has no way to
        # express a per-parent limit, so it gets its own windowed pass.
        if optimizer and self._backend._relation_connections:
            from strawberry_orm.batching import (
                extensions_include_relation_connections,
            )

            if not extensions_include_relation_connections(extensions):
                extensions.insert(0, self.relation_connection_extension())

        from strawberry_orm.cover import rebuildable_schema_class
        from strawberry_orm.leaf_fields import leaf_skipping_schema_class
        from strawberry_orm.relay.connection import paged_in_scope_schema_class
        from strawberry_orm.type_names import refuse_merged_types

        schema_class = leaf_skipping_schema_class(schema_class, self._backend)
        schema_class = rebuildable_schema_class(schema_class)
        if tags is not None:
            schema_class = tagged_schema_class(schema_class, tags)
        schema_class = paged_in_scope_schema_class(schema_class)
        schema = schema_class(extensions=list(extensions), **kwargs)
        reached = reached_types(schema)
        _refuse_unbuilt(reached)
        self._backend.check_scoped_order_traversal(reached)
        merged = refuse_merged_types(schema)
        # Which types each input serves is only known once the schema shows
        # what it reaches, so the inputs are cut in a second build. One served
        # in place of another of its name is cut as well, so that the second
        # build can tell whether the two are cut alike.
        cuts = self._backend.input_cuts(
            reached | merged, getattr(schema_class, "_orm_tags", None), served(schema)
        )
        if not cuts:
            return schema
        covered = build_covered(schema_class, cuts, extensions=extensions, **kwargs)
        refuse_merged_types(covered)
        return covered

    def batching_extension(self) -> type[SchemaExtension]:
        from strawberry_orm.batching import BatchingExtension

        return BatchingExtension.configure(self._backend, self._backend._store)

    def relation_connection_extension(self) -> type[SchemaExtension]:
        from strawberry_orm.batching import RelationConnectionExtension

        return RelationConnectionExtension.configure(
            self._backend, self._backend._store
        )

    def lazy_resolution_extension(self, **kwargs: Any) -> type[SchemaExtension]:
        from strawberry_orm.lazy_resolution import LazyResolutionExtension

        mode = kwargs.pop("mode", None) or getattr(
            self._backend, "_lazy_resolution", "warn"
        )
        return LazyResolutionExtension.configure(self._backend, mode=mode, **kwargs)


def _infer_model_from_types(filters: Any | None, order: Any | None) -> type:
    """Extract the ORM model class from filter/order types on ``__orm_model__``."""
    for source in (filters, order):
        if source is not None:
            model = getattr(source, "__orm_model__", None)
            if model is not None:
                return model
    raise ValueError(
        "Cannot infer model: neither the filter nor the order type has "
        "an __orm_model__ attribute.  Pass types created by orm.filter() / orm.order()."
    )


#: Set to ``0``, ``false``, ``no`` or ``off``, turns ``warn_missing_scope`` off
#: for every ORM built in the process that does not pass it.
WARN_MISSING_SCOPE_ENVIRONMENT = "STRAWBERRY_ORM_WARN_MISSING_SCOPE"


def _create_backend(name: BackendName, **kwargs: Any) -> Backend:
    if "warn_missing_scope" not in kwargs:
        setting = os.environ.get(WARN_MISSING_SCOPE_ENVIRONMENT, "")
        if setting.strip().lower() in ("0", "false", "no", "off"):
            kwargs["warn_missing_scope"] = False

    if name == "django":
        from strawberry_orm.backends.django import DjangoBackend

        return DjangoBackend(**kwargs)
    elif name == "sqlalchemy":
        from strawberry_orm.backends.sqlalchemy import SQLAlchemyBackend

        return SQLAlchemyBackend(**kwargs)
    elif name == "tortoise":
        from strawberry_orm.backends.tortoise import TortoiseBackend

        return TortoiseBackend(**kwargs)
    else:
        raise ValueError(
            f"Unknown backend {name!r}. Choose from: django, sqlalchemy, tortoise"
        )
