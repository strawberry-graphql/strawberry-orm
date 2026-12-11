"""Apply generated upsert inputs and ref lists, governed by each projection.

``orm.apply_upsert()`` and every item of ``orm.apply_ref_list()`` run here.
The walk reads the policy the generated input types carry
(``__upsert_policy__`` and ``__relation_policy__``), so a payload built in
Python is held to the same rules as one the schema validated.

Every payload is validated in full before the first write. The walk itself is
a generator: each backend call, repo hook and ``authorize`` call returns a
value or an awaitable and is yielded to a driver, so one walk serves both
sync and async sessions.
"""

from __future__ import annotations

import inspect
import unicodedata
from collections.abc import Callable, Generator, Iterable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import cache
from typing import Any, NoReturn

import strawberry
from strawberry.relay import GlobalID

from strawberry_orm._quoting import quoted
from strawberry_orm.backends._base import input_to_dict
from strawberry_orm.repo import AbstractRepo, _allows, _overrides, _require

_OPERATIONS = ("create", "update", "upsert", "unlink", "delete")
_PLAIN_OPERATIONS = ("create", "update", "unlink", "delete")
#: The ``on_after_*`` hooks a repo inherits, which do nothing.
_NO_AFTER_HOOK = (AbstractRepo.on_after_create, AbstractRepo.on_after_update)
#: The most values one batched lookup binds, across its columns.
BATCH_VALUES = 500
#: What a prefetched lookup holds when nothing was prefetched for it.
_UNKNOWN = object()

Steps = Generator[Any, Any, Any]


class UpsertValidationError(ValueError):
    """A nested write payload breaks the rules of its projection."""


class UpsertNotFoundError(LookupError):
    """An upsert without ``create`` matched nothing, or an id named no row."""


_WRITING: ContextVar[bool] = ContextVar("strawberry_orm_writing", default=False)


def is_writing() -> bool:
    """Whether ``orm.apply_upsert()`` or ``orm.apply_ref_list()`` is running.

    A write decides on what it reads: the rows it looks up, its repos'
    scopes, and its hooks' and ``authorize``'s own queries. While this is
    true, a session or router sending reads to a replica must send them
    where the write goes, or the write decides on rows as they were.
    """
    return _WRITING.get()


@contextmanager
def writing() -> Iterator[None]:
    """Mark a write running, for :func:`is_writing`."""
    token = _WRITING.set(True)
    try:
        yield
    finally:
        _WRITING.reset(token)


def run_sync(steps: Steps) -> Any:
    """Drive *steps* on a sync session."""
    value = None
    try:
        while True:
            effect = steps.send(value)
            if inspect.isawaitable(effect):
                if inspect.iscoroutine(effect):
                    effect.close()
                steps.close()
                raise TypeError(
                    "A repo hook or authorize callback returned an awaitable "
                    "during a write on a sync session; make it synchronous"
                )
            value = effect
    except StopIteration as stop:
        return stop.value


async def run_async(steps: Steps) -> Any:
    """Drive *steps* on an async session."""
    value = None
    try:
        while True:
            effect = steps.send(value)
            value = await effect if inspect.isawaitable(effect) else effect
    except StopIteration as stop:
        return stop.value


@dataclass(frozen=True)
class _Parent:
    """The row a nested to-many item hangs off. ``instance`` is unset while validating."""

    model: type
    spec: Any
    instance: Any = None


def _is_set(value: Any) -> bool:
    return value is not strawberry.UNSET and value is not None


def _unwrap(field_type: Any) -> Any:
    while hasattr(field_type, "of_type"):
        field_type = field_type.of_type
    return field_type


@cache
def _declared_fields(cls: type) -> dict[str, Any]:
    return {
        field.python_name: _unwrap(field.type)
        for field in cls.__strawberry_definition__.fields  # type: ignore[attr-defined]
    }


def _type_name(cls: type) -> str:
    return cls.__strawberry_definition__.name  # type: ignore[attr-defined]


def _scalars(payload: Any, cls: type) -> dict[str, Any]:
    relations = cls.__orm_relations__  # type: ignore[attr-defined]
    inputs = cls.__orm_inputs__  # type: ignore[attr-defined]
    return {
        name: getattr(payload, name)
        for name in cls.__dataclass_fields__  # type: ignore[attr-defined]
        if name != "id"
        and name not in relations
        and name not in inputs
        and getattr(payload, name) is not strawberry.UNSET
    }


def _inputs(payload: Any, cls: type) -> dict[str, Any]:
    """What *payload* sent for the inputs ``_meta.inputs`` declares on *cls*."""
    return {
        name: getattr(payload, name)
        for name in getattr(cls, "__orm_inputs__", ())
        if getattr(payload, name) is not strawberry.UNSET
    }


def _expect(value: Any, cls: type) -> None:
    if not isinstance(value, cls):
        raise UpsertValidationError(
            f"Expected {_type_name(cls)}, got {type(value).__name__}"
        )


def _selected_operation(payload: Any, cls: type) -> tuple[str, Any]:
    policy = cls.__relation_policy__  # type: ignore[attr-defined]
    sent = [op for op in _OPERATIONS if _is_set(getattr(payload, op, strawberry.UNSET))]
    if len(sent) != 1:
        allowed = ", ".join(op for op in _OPERATIONS if op in policy["allowed_ops"])
        raise UpsertValidationError(
            f"{_type_name(cls)} takes exactly one of {allowed}; "
            f"got {', '.join(sent) or 'none'}"
        )
    operation = sent[0]
    if operation not in policy["allowed_ops"]:
        raise UpsertValidationError(
            f"{_type_name(cls)} does not allow the {operation} operation"
        )
    return operation, getattr(payload, operation)


def _plain_operation(ref: Any) -> tuple[str, Any]:
    """The one operation a hand-built ``orm.ref()`` item selects."""
    sent = [
        (op, getattr(ref, op))
        for op in _PLAIN_OPERATIONS
        if _is_set(getattr(ref, op, strawberry.UNSET))
    ]
    if len(sent) != 1:
        raise UpsertValidationError(
            f"{type(ref).__name__} takes exactly one of "
            f"{', '.join(_PLAIN_OPERATIONS)}; got "
            f"{', '.join(op for op, _value in sent) or 'none'}"
        )
    return sent[0]


def has_upsert(ref: Any) -> bool:
    """Whether *ref* selects the ``upsert`` operation."""
    return _is_set(getattr(ref, "upsert", strawberry.UNSET))


def _finds_its_own(repo: AbstractRepo) -> bool:
    """Whether *repo* overrides how an upsert finds the row it matches."""
    cls = type(repo)
    return (
        cls.find_for_upsert is not AbstractRepo.find_for_upsert
        or cls.find_for_upsert_async is not AbstractRepo.find_for_upsert_async
    )


def _finds_many_its_own(repo: AbstractRepo) -> bool:
    """Whether *repo* overrides how a list's upserts find their rows together."""
    cls = type(repo)
    return (
        cls.find_many_for_upsert is not AbstractRepo.find_many_for_upsert
        or cls.find_many_for_upsert_async is not AbstractRepo.find_many_for_upsert_async
    )


def _batches_finds(repo: AbstractRepo) -> bool:
    """Whether a list's upsert lookups through *repo* can be made together.

    Not when only the per-row lookup is overridden: it would be called for
    every item before the first is written, where it is called as each is.
    """
    return _finds_many_its_own(repo) or not _finds_its_own(repo)


def _batches_gets(repo: AbstractRepo) -> bool:
    """Whether a list's rows named by key can be read through *repo* together."""
    cls = type(repo)
    own_get = (
        cls._get is not AbstractRepo._get
        or cls._get_async is not AbstractRepo._get_async
    )
    own_many = (
        cls._get_many is not AbstractRepo._get_many
        or cls._get_many_async is not AbstractRepo._get_many_async
    )
    return own_many or not own_get


def loose_key(values: Iterable[Any]) -> tuple[Any, ...]:
    """*values* as a database collation may compare them.

    Text is folded for case, accents, width and trailing spaces, which the
    collations of common databases ignore, so two values one of them takes
    for the same are the same here; anything else is compared as it is.
    """
    return tuple(_loose(value) for value in values)


def _loose(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    decomposed = unicodedata.normalize("NFKD", value)
    bare = "".join(char for char in decomposed if not unicodedata.combining(char))
    return ("text", bare.casefold().rstrip())


def match_lookups(
    lookups: Sequence[dict[str, Any]],
    rows: Sequence[Any],
    value_of: Callable[[Any, str], Any],
    *,
    limit: int,
) -> list[list[Any] | None]:
    """Hand each of *lookups* the *rows* a batched statement read for them all.

    *rows* are those matching any lookup, read with *limit*; *value_of*
    reads a field off one. Each row goes to the lookups whose values it
    holds, compared as :func:`loose_key` compares them. A lookup gets
    ``None``, to be made on its own, when the statement may have stopped at
    its limit, when a row matches no lookup (the database compared values
    in a way not foreseen here), or when it is one of several lookups that
    differ but compare the same.
    """
    unknown: list[list[Any] | None] = [None] * len(lookups)
    if not lookups or len(rows) >= limit:
        return unknown
    names = list(lookups[0])
    exact: dict[tuple[Any, ...], tuple[Any, ...]] = {}
    keyed: dict[tuple[Any, ...], list[int]] = {}
    clashing: set[tuple[Any, ...]] = set()
    for index, lookup in enumerate(lookups):
        values = tuple(lookup[name] for name in names)
        key = loose_key(values)
        if exact.setdefault(key, values) != values:
            clashing.add(key)
        keyed.setdefault(key, []).append(index)
    found: list[list[Any] | None] = [[] for _ in lookups]
    for row in rows:
        try:
            key = loose_key(value_of(row, name) for name in names)
            indexes = keyed.get(key)
        except TypeError:
            indexes = None
        if indexes is None:
            return unknown
        for index in indexes:
            matched = found[index]
            if matched is not None:
                matched.append(row)
    for key in clashing:
        for index in keyed[key]:
            found[index] = None
    return found


class UpsertWriter:
    """Validates and applies one nested write for a single call."""

    def __init__(
        self,
        backend: Any,
        ops: Any,
        info: Any,
        authorize: Callable[..., bool] | None = None,
    ) -> None:
        self._backend = backend
        self._ops = ops
        self._info = info
        self._authorize = authorize
        self._repos: dict[type, AbstractRepo] = {}
        self._after: list[tuple[Callable[..., Any], Any]] = []
        #: ``batch_writes``: the rows looked up for a list's items before
        #: the first is written, by lookup, until each item takes its own.
        self._batch = bool(getattr(backend, "_batch_writes", False))
        self._prefetched = _Prefetched(backend, ops)
        #: Items a write may carry, all its lists included (``max_write_items``).
        self._max_items: int | None = getattr(backend, "_max_write_items", None)
        self._items = 0

    # -- Entry points ----------------------------------------------------------

    def validate_root(self, payload: Any) -> None:
        cls = type(payload)
        if getattr(cls, "__upsert_policy__", None) is None:
            raise TypeError(
                "apply_upsert() takes an input built by "
                "orm.mutations.upsert_node_input()"
            )
        self._items = 0
        self._count_item()
        self._validate_upsert(payload, cls, (), None)

    def _count_item(self) -> None:
        """Count one more item, refusing a write carrying more than allowed."""
        self._items += 1
        if self._max_items is not None and self._items > self._max_items:
            raise UpsertValidationError(
                f"A write may carry at most {self._max_items} items, counting "
                f"every list item and the root (max_write_items)"
            )

    def apply_root(self, payload: Any) -> Steps:
        instance, _matched = yield from self._upsert(payload, type(payload), None)
        yield from self._run_after_hooks()
        return instance

    def validate_refs(self, parent_model: type, spec: Any, refs: list[Any]) -> None:
        """Check every list item before ``apply_ref_list`` writes anything."""
        if spec.kind != "many":
            raise TypeError(
                f"apply_ref_list() takes a to-many relation; "
                f"{parent_model.__name__}.{spec.name} links a single row"
            )
        parent = _Parent(parent_model, spec)
        self._items = 0
        for ref in refs:
            self._count_item()
            ref_cls = type(ref)
            if getattr(ref_cls, "__relation_policy__", None) is not None:
                self._validate_container(ref, ref_cls, (parent_model,), parent)
            elif has_upsert(ref):
                upsert_cls = type(ref.upsert)
                if getattr(upsert_cls, "__upsert_policy__", None) is None:
                    raise TypeError(
                        f"The upsert arm of {ref_cls.__name__} must be built by "
                        f"orm.mutations; got {upsert_cls.__name__}"
                    )
                self._validate_upsert(ref.upsert, upsert_cls, (parent_model,), parent)
            elif _plain_operation(ref)[0] == "unlink":
                self._validate_unlink(spec.related_model, parent)

    def apply_refs(self, parent_instance: Any, spec: Any, refs: list[Any]) -> Steps:
        """Apply validated ``apply_ref_list`` items to *parent_instance*, in order.

        A plain item that ``authorize`` denies is skipped, and so is an update
        of a row the repo cannot see; every other refusal raises.
        """
        parent = _Parent(type(parent_instance), spec, parent_instance)
        prefetched = yield from self._prefetch(parent, refs, None)
        for ref in refs:
            if has_upsert(ref):
                child, matched = yield from self._upsert(
                    ref.upsert, type(ref.upsert), parent
                )
                if matched:
                    yield from self._check_link(parent, child)
                else:
                    yield from self._check_joined(parent, child)
                yield from self._link(parent, child)
            else:
                yield from self._apply_plain_ref(parent, *_plain_operation(ref))
        self._forget(prefetched)
        yield from self._run_after_hooks()

    def _after_write(self, hook: Callable[..., Any], instance: Any) -> None:
        """Run an ``on_after_*`` *hook* once the whole write has passed its checks.

        A check later in the same write can still refuse it and roll it back,
        and the side effects the hooks are for cannot be rolled back with it.
        """
        if getattr(hook, "__func__", None) not in _NO_AFTER_HOOK:
            self._after.append((hook, instance))

    def _run_after_hooks(self) -> Steps:
        # What ``batch_writes`` put off is written before anything is checked.
        yield self._ops.flush()
        after, self._after = self._after, []
        if after:
            # The database checks some of the write only as it is flushed or
            # committed, which would be after the hooks.
            yield self._ops.check_constraints()
        for hook, instance in after:
            yield hook(instance, self._info)

    # -- Batched lookups (``batch_writes=True``) ---------------------------------
    #
    # Before the first item of a list is written, the rows its upserts match
    # and the rows its items name by key are read together: one statement
    # for each model, repo and set of fields looked up on, under the same
    # scopes the item's own lookup applies. Each item takes what was read
    # for it, and looks its row up itself when nothing was.
    #
    # What a write in between changes is not read again, so each write the
    # walk makes forgets what it could have changed: the lookups whose fields
    # an update set, those a created row matches, and the row written; a
    # delete, which can cascade anywhere, forgets everything.

    def _prefetch(
        self, parent: _Parent, items: Sequence[Any], cls: type | None
    ) -> Generator[Any, Any, list[tuple[Any, ...]]]:
        """Read together the rows *items*, one list under *parent*, look up.

        *cls* is the list's generated input type, or ``None`` for the items
        of ``apply_ref_list``. Returns the keys read, for :meth:`_forget`.
        """
        if not self._batch or len(items) < 2:
            return []
        finds: dict[tuple[Any, ...], dict[tuple[Any, ...], dict[str, Any]]] = {}
        gets: dict[type, dict[tuple[Any, ...], Any]] = {}
        for item in items:
            lookup = self._lookup_of(parent, item, cls)
            if lookup is None:
                continue
            kind, model, query = lookup
            if kind == "get":
                if not _batches_gets(self._repo(model)):
                    continue
                key = ("get", model, query)
                if _hashable(key) and query is not None:
                    gets.setdefault(model, {})[key] = query
                continue
            repo = self._repo(model)
            key = self._find_key(repo, model, query)
            if key is None or not _batches_finds(repo):
                continue
            shape = (model, type(repo), repo.model, tuple(query))
            finds.setdefault(shape, {})[key] = query
        read: list[tuple[Any, ...]] = []
        for (model, *_repo, names), queries in finds.items():
            if len(queries) < 2:
                continue
            repo = self._repo(model)
            for chunk in _chunks(list(queries.items()), BATCH_VALUES // len(names)):
                found = yield self._ops.find_many(
                    repo, model, [query for _key, query in chunk]
                )
                reread = _finds_many_its_own(repo)
                for (key, _query), rows in zip(chunk, found, strict=True):
                    if rows is not None:
                        self._prefetched.put(key, rows)
                        read.append(key)
                if reread:
                    # Read again through scope_query, as an override's row is.
                    yield from self._prefetch_gets(
                        model,
                        {
                            ("get", model, self._ops.pk_value(row)): (
                                self._ops.pk_value(row)
                            )
                            for _key, _query in chunk
                            for row in self._prefetched.get(_key) or ()
                        },
                        read,
                    )
        for model, keyed in gets.items():
            if len(keyed) >= 2:
                yield from self._prefetch_gets(model, keyed, read)
        return read

    def _prefetch_gets(
        self, model: type, keyed: dict[tuple[Any, ...], Any], read: list[Any]
    ) -> Steps:
        keyed = {key: pk for key, pk in keyed.items() if key not in self._prefetched}
        repo = self._repo(model)
        for chunk in _chunks(list(keyed.items()), BATCH_VALUES):
            found = yield self._ops.get_many(repo, model, [pk for _key, pk in chunk])
            for (key, _pk), row in zip(chunk, found, strict=True):
                self._prefetched.put(key, [] if row is None else [row])
                read.append(key)

    def _lookup_of(
        self, parent: _Parent, item: Any, cls: type | None
    ) -> tuple[str, type, Any] | None:
        """What *item* looks its row up by, if anything: a key or an upsert's query."""
        if cls is None:
            if has_upsert(item):
                return self._upsert_lookup(parent, item.upsert, type(item.upsert))
            operation, value = _plain_operation(item)
            model = parent.spec.related_model
        else:
            operation, value = _selected_operation(item, cls)
            if operation == "upsert":
                return self._upsert_lookup(
                    parent, value, _declared_fields(cls)["upsert"]
                )
            model = cls.__orm_model__  # type: ignore[attr-defined]
        if operation == "create":
            return None
        try:
            # An id no row can have is refused when its item is reached.
            return "get", model, self._pk(value.id, model)
        except UpsertValidationError:
            return None

    def _upsert_lookup(
        self, parent: _Parent, payload: Any, cls: type
    ) -> tuple[str, type, Any]:
        query = dict(self._where_values(payload, cls))
        query.update(self._ops.parent_scope(parent.instance, parent.spec))
        return "find", cls.__orm_model__, query  # type: ignore[attr-defined]

    def _find_key(
        self, repo: AbstractRepo, model: type, query: dict[str, Any]
    ) -> tuple[Any, ...] | None:
        """What tells an upsert's lookup from another's, if it can be read in a batch.

        Not one testing a field for ``None``, which a batch's ``IN`` cannot.
        """
        if not self._batch or any(value is None for value in query.values()):
            return None
        key = ("find", model, type(repo), repo.model, tuple(sorted(query.items())))
        return key if _hashable(key) else None

    def _take(self, key: tuple[Any, ...] | None) -> Any:
        """The rows read for *key* before its item was reached, once, or ``_UNKNOWN``."""
        if key is None or not self._prefetched:
            return _UNKNOWN
        return self._prefetched.pop(key, _UNKNOWN)

    def _forget(self, keys: Iterable[tuple[Any, ...]]) -> None:
        for key in keys:
            self._prefetched.pop(key, None)

    def _wrote(
        self,
        instance: Any,
        names: Iterable[str] | None = None,
        *,
        relinked: bool = False,
    ) -> None:
        """Forget what writing *instance* can have changed.

        *names* are the fields an update set, ``None`` for a created row;
        *relinked* says the update pointed one of its links elsewhere, which
        may set a key it holds.
        """
        if self._prefetched:
            self._prefetched.wrote(instance, names, relinked=relinked)

    def _holds_key(self, parent: _Parent, child: Any) -> bool:
        """Whether *child* already holds the key linking it into *parent*'s list."""
        if not self._prefetched or parent.spec.relation_mode != "reverse_fk":
            return False
        scope = self._ops.parent_scope(parent.instance, parent.spec)
        missing = object()
        return all(
            getattr(child, name, missing) == value for name, value in scope.items()
        )

    def _relinked(self, parent: _Parent, child: Any) -> None:
        """Forget what linking *child* into *parent*'s list, or out of it, changed.

        Only a reverse foreign key's list sets a field on *child*: its key.
        """
        if self._prefetched and parent.spec.relation_mode == "reverse_fk":
            self._wrote(
                child,
                self._ops.parent_scope(parent.instance, parent.spec).keys(),
                relinked=True,
            )

    # -- Validation (no I/O) ---------------------------------------------------

    def _visit(
        self, model: type, max_visits: int | None, path: tuple[type, ...]
    ) -> tuple[type, ...]:
        visits = path.count(model) + 1
        if max_visits is not None and visits > max_visits:
            raise UpsertValidationError(
                f"{self._called(model, 'One type')} appears {visits} times on one "
                f"nesting path; its projection allows at most {max_visits} (maxVisits)"
            )
        return (*path, model)

    def _validate_upsert(
        self,
        payload: Any,
        cls: type,
        path: tuple[type, ...],
        parent: _Parent | None,
    ) -> None:
        model = cls.__orm_model__  # type: ignore[attr-defined]
        policy = cls.__upsert_policy__  # type: ignore[attr-defined]
        path = self._visit(model, policy["max_visits"], path)
        where = self._where_values(payload, cls)
        fields = _declared_fields(cls)

        update = getattr(payload, "update", strawberry.UNSET)
        if _is_set(update):
            if policy["on_match"] != "UPDATE":
                raise UpsertValidationError(
                    f"{_type_name(cls)} takes no update: a matched "
                    f"{self._called(model, 'row')} is not modified"
                )
            _expect(update, fields["update"])
            self._validate_model_input(update, fields["update"], path, parent)

        create = getattr(payload, "create", strawberry.UNSET)
        if _is_set(create):
            if "create" not in fields:
                raise UpsertValidationError(
                    f"{_type_name(cls)} takes no create: its projection does not "
                    f"create a {self._called(model, 'row')}"
                )
            _expect(create, fields["create"])
            creatable = fields["create"].__dataclass_fields__
            for name, value in where.items():
                if name == "id":
                    continue
                # A miss seeds the new row from where, so a field create does
                # not offer would be written past its allowlist.
                if name not in creatable:
                    raise UpsertValidationError(
                        f"{_type_name(cls)}: where.{name} cannot be sent with "
                        f"create, because a new {self._called(model, 'row')} would "
                        f"be written with it and create does not allow {name}"
                    )
                sent = getattr(create, name, strawberry.UNSET)
                if sent is not strawberry.UNSET and sent != value:
                    raise UpsertValidationError(
                        f"{_type_name(cls)}: where.{name} and create.{name} differ"
                    )
            self._validate_model_input(create, fields["create"], path, parent)

    def _validate_model_input(
        self,
        payload: Any,
        cls: type,
        path: tuple[type, ...],
        parent: _Parent | None,
    ) -> None:
        if parent is not None and parent.spec.relation_mode == "reverse_fk":
            for attr in self._ops.back_reference(parent.model, parent.spec):
                if attr is not None and _is_set(
                    getattr(payload, attr, strawberry.UNSET)
                ):
                    raise UpsertValidationError(
                        f"{_type_name(cls)}.{attr} cannot be set: the row is nested "
                        f"under {self._relation(parent)}"
                    )

        fields = _declared_fields(cls)
        model = cls.__orm_model__  # type: ignore[attr-defined]
        for name, spec in cls.__orm_relations__.items():  # type: ignore[attr-defined]
            value = getattr(payload, name, strawberry.UNSET)
            if not _is_set(value):
                continue
            if spec.kind == "single":
                self._validate_container(value, fields[name], path, None)
                continue
            if not isinstance(value, (list, tuple)):
                raise UpsertValidationError(
                    f"{_type_name(cls)}.{name} must be a list of {_type_name(fields[name])}"
                )
            child_parent = _Parent(model, spec)
            for item in value:
                self._count_item()
                self._validate_container(item, fields[name], path, child_parent)

    def _validate_container(
        self,
        payload: Any,
        cls: type,
        path: tuple[type, ...],
        parent: _Parent | None,
    ) -> None:
        _expect(payload, cls)
        operation, value = _selected_operation(payload, cls)
        policy = cls.__relation_policy__  # type: ignore[attr-defined]
        model = cls.__orm_model__  # type: ignore[attr-defined]
        fields = _declared_fields(cls)

        on_replace = getattr(payload, "on_replace", strawberry.UNSET)
        if _is_set(on_replace):
            on_replace = getattr(on_replace, "value", on_replace)
            if on_replace not in policy["on_replace_options"]:
                raise UpsertValidationError(
                    f"{_type_name(cls)} does not allow onReplace {on_replace}"
                )

        if operation == "upsert":
            _expect(value, fields["upsert"])
            self._validate_upsert(value, fields["upsert"], path, parent)
        elif operation in ("create", "update"):
            _expect(value, fields[operation])
            child_path = self._visit(model, policy["max_visits"], path)
            if operation == "update":
                self._pk(value.id, model)
            self._validate_model_input(value, fields[operation], child_path, parent)
        else:
            self._pk(value.id, model)
            if operation == "unlink" and parent is not None:
                self._validate_unlink(model, parent)

    def _validate_unlink(self, model: type, parent: _Parent) -> None:
        unlinked, relation = self._called(model, "A row"), self._relation(parent)
        if parent.spec.deletes_orphans:
            raise UpsertValidationError(
                f"{unlinked} cannot be unlinked from {relation}: {relation} "
                f"deletes the rows it lets go of, so send delete instead"
            )
        if parent.spec.relation_mode == "reverse_fk" and not parent.spec.nullable:
            raise UpsertValidationError(
                f"{unlinked} cannot be unlinked from {relation}: its foreign key "
                f"is not nullable"
            )
        if parent.spec.link_is_key:
            raise UpsertValidationError(
                f"{unlinked} cannot be unlinked from {relation}: its link to that "
                f"row is its key, or picks its type"
            )

    def _where_values(self, payload: Any, cls: type) -> dict[str, Any]:
        where_cls = _declared_fields(cls)["where"]
        where = getattr(payload, "where", strawberry.UNSET)
        if not _is_set(where):
            raise UpsertValidationError(f"{_type_name(cls)} requires where")
        _expect(where, where_cls)
        values = {
            name: getattr(where, name)
            for name in where_cls.__dataclass_fields__
            if getattr(where, name) is not strawberry.UNSET
        }
        if not values:
            raise UpsertValidationError(
                f"{_type_name(where_cls)} needs at least one field"
            )
        if "id" in values:
            values["id"] = self._pk(values["id"], cls.__orm_model__)  # type: ignore[attr-defined]
        return values

    def _pk(self, raw: Any, model: type) -> Any:
        """Accept a raw primary key or a Relay global ID for *model*."""
        if raw is None:
            named = self._backend.type_name_of(model)
            raise UpsertValidationError(
                f"A {named} id cannot be null" if named else "An id cannot be null"
            )
        if isinstance(raw, str):
            try:
                global_id = GlobalID.from_id(raw)
            except ValueError:
                pass
            else:
                registry = self._backend._type_registry
                owner = registry.get(global_id.type_name)
                if owner is model:
                    raw = global_id.node_id
                elif owner is not None:
                    raise UpsertValidationError(
                        f"{quoted(raw)} is a global ID for {global_id.type_name}, "
                        f"not {self._called(model, 'the type this id is for')}"
                    )
        return self._ops.coerce_pk(model, raw)

    def _called(self, model: type, otherwise: str) -> str:
        """What a client calls *model*'s rows, or *otherwise* if no type says."""
        return self._backend.type_name_of(model) or otherwise

    def _check_keeps_row(self, instance: Any, data: dict[str, Any]) -> None:
        """Refuse update *data* setting a key: saved, it writes another row, or
        turns this one into a row of another model."""
        model = type(instance)
        moved = sorted(self._backend._row_keys(model) & data.keys())
        if moved:
            raise UpsertValidationError(
                f"An update cannot set {', '.join(moved)}: it picks which "
                f"{self._called(model, 'row')} is written, or its type"
            )

    def _check_makes_its_model(self, model: type, data: dict[str, Any]) -> None:
        """Refuse create *data* picking the model the row is a row of.

        The model the write was asked for sets it, and only that model's
        repos are asked about the row.
        """
        picked = sorted(self._backend._model_keys(model) & data.keys())
        if picked:
            raise UpsertValidationError(
                f"A create cannot set {', '.join(picked)}: it picks the type "
                f"of the {self._called(model, 'row')} created"
            )

    def _relation(self, parent: _Parent) -> str:
        """*parent*'s relation, named after the type a client knows its rows by."""
        named = self._backend.type_name_of(parent.model)
        return f"{named}.{parent.spec.name}" if named else parent.spec.name

    # -- Writes ----------------------------------------------------------------

    def _repo(self, model: type) -> AbstractRepo:
        if model not in self._repos:
            repo = self._backend.get_repo(model)
            if repo is None:
                repo = AbstractRepo(self._backend)
                repo.model = model
            self._repos[model] = repo
        return self._repos[model]

    def _owner(self, model: type, row: Any) -> type:
        """The model whose repo governs *row*, a row read as a *model* row."""
        return self._owner_of(model, type(row))

    def _owner_of(self, model: type, row_model: type) -> type:
        """The model whose repo governs a *row_model* row, read as a *model* row.

        A row of a subclass is its own model's, unless that model's repo is
        *model*'s exactly: the same class, for the same model. One repo class
        registered for both, or the one ``policy=`` makes, can answer for
        each model differently, so its ``self.model`` must be the row's.
        """
        if row_model is model:
            return model
        mine, base = self._repo(row_model), self._repo(model)
        if type(mine) is type(base) and mine.model is base.model:
            return model
        return row_model

    def _row_model(
        self, model: type, row: Any
    ) -> Generator[Any, Any, tuple[type | None, list[type]]]:
        """The model *row*, read as a *model* row, is a row of, and its siblings.

        A Django multi-table child, or a SQLAlchemy joined-table subclass
        without a discriminator, reads as a row of its base, and only its own
        table holds it apart. Where such a subclass has a repo of its own, a
        row its table holds is its own: the deepest such subclass's. ``None``
        when two of them, neither inheriting the other, hold it, so no one
        repo can answer for it.

        The siblings are the other subclasses with a repo of their own whose
        tables hold the row: it is a row of theirs too, though they do not
        own it. The subclasses looked in are those an upsert's lookup is
        scoped by (see ``BaseBackend.classes_holding``).
        """
        loaded = type(row)
        apart = self._backend.classes_written_apart(
            self._repo(model), self._backend.classes_holding(loaded)
        )
        if not apart:
            return loaded, []
        yield from self._settle(row)
        holders = yield self._ops.holders(row, list(apart))
        beside = [holder for holder in holders if not issubclass(holder, loaded)]
        below = [holder for holder in holders if holder not in beside]
        if not below:
            return loaded, beside
        deepest = max(below, key=lambda holder: len(holder.__mro__))
        if all(issubclass(deepest, holder) for holder in below):
            return deepest, beside
        return None, beside

    def _owned(self, model: type, row: Any) -> Generator[Any, Any, tuple[type, Any]]:
        """*row*, read through *model*'s repo, and the model whose repo owns it.

        The lookup applied only *model*'s ``scope_query``. A row is a row of
        each model its own inherits, and of each sibling holding it, so it
        reads as absent unless the repo of the row's own model, of each of
        its bases, and of each sibling and its bases can see it too.
        """
        if row is None:
            return model, None
        row_model, beside = yield from self._row_model(model, row)
        if row_model is None:
            return model, None
        owner = self._owner_of(model, row_model)
        pk = self._ops.pk_value(row)
        applied = {self._scope_of(model)}
        governing = [
            scoping
            for holder in (owner, *beside)
            for scoping in self._backend.models_inherited(holder)[::-1]
        ]
        for scoping in governing:
            scope = self._scope_of(scoping)
            if scope in applied or (
                scoping is not owner and self._backend.get_repo(scoping) is None
            ):
                continue
            applied.add(scope)
            found = yield self._ops.get(self._repo(scoping), scoping, pk)
            if found is None:
                return owner, None
            if scoping is owner:
                row = found
        return owner, row

    def _scope_of(self, model: type) -> tuple[type, Any]:
        """What tells one repo's ``scope_query`` from another's, for *model*."""
        repo = self._repo(model)
        return type(repo), repo.model

    def _get(self, model: type, pk: Any) -> Generator[Any, Any, tuple[type, Any]]:
        """The *model* row *pk* names, if the repos let the caller see it, and its owner."""
        found = self._take(("get", model, pk))
        if found is _UNKNOWN:
            row = yield self._ops.get(self._repo(model), model, pk)
        else:
            row = found[0] if found else None
        return (yield from self._owned(model, row))

    def _concerned(
        self, model: type, row: Any = None
    ) -> Generator[Any, Any, list[type]]:
        """Every model a write of *row*, read as a *model* row, is checked against.

        A row is a row of each model its own model inherits, so ``authorize``
        and the repos' ``can_*`` are asked about all of them, whichever one
        the write reaches it through: *model* and its bases, then the row's
        own model and its bases. A row read as its base is looked for in the
        tables of the subclasses read as their base, and a row of one of them
        in its siblings' (see :meth:`_row_model`). Without a row, a create,
        *model* and its bases.
        """
        models = self._backend.models_inherited(model)
        if row is not None:
            loaded = type(row)
            subclasses = self._backend.classes_holding(loaded)
            if self._authorize is None:
                # Only a repo of its own can answer for a subclass differently.
                subclasses = list(
                    self._backend.classes_written_apart(self._repo(loaded), subclasses)
                )
            own = [loaded]
            if subclasses:
                yield from self._settle(row)
                own = (yield self._ops.holders(row, subclasses)) or own
            for found in own:
                models = [*models, *self._backend.models_inherited(found)]
        return list(dict.fromkeys(models))

    def _settle(self, *values: Any) -> Steps:
        """Write what ``batch_writes`` put off, if one of *values* is a row not written yet.

        Such a row has no key until it is, so it is written before anything
        reads its key or hands it to code of yours. A ``dict`` among *values*,
        a create's data, is looked through.
        """
        pending = self._ops.is_pending
        for value in values:
            held = value.values() if isinstance(value, dict) else (value,)
            if any(pending(row) for row in held):
                yield self._ops.flush()
                return

    def _settle_for(self, repo: AbstractRepo, method: str, *values: Any) -> Steps:
        """:meth:`_settle`, before *repo*'s *method* is called, if it is the repo's own."""
        if _overrides(repo, method):
            yield from self._settle(*values)

    def _check_repos(self, models: list[type], method: str, *args: Any) -> Steps:
        """Ask *method* of the repo of each of *models*, each repo once."""
        asked: list[tuple[type, Any]] = []
        for model in models:
            repo = self._repo(model)
            if (type(repo), repo.model) in asked:
                continue
            asked.append((type(repo), repo.model))
            yield from self._settle_for(repo, method, *args)
            allowed = yield getattr(repo, method)(*args, self._info)
            _require(allowed, f"AbstractRepo.{method}")

    def _authorized(self, action: str, model: type, pk: Any) -> Steps:
        if self._authorize is None:
            return True
        allowed = yield self._authorize(action, model, pk, self._info)
        return _allows(allowed, "authorize")

    def _authorize_denied(self, action: str, model: type) -> NoReturn:
        named = self._backend.type_name_of(model)
        on = f" on {named}" if named else ""
        raise PermissionError(f"authorize denied the {action} operation{on}")

    def _denied(
        self, action: str, models: list[type], row: Any = None
    ) -> Generator[Any, Any, type | None]:
        """The first of *models* ``authorize`` denies *action* on *row* as.

        Asked once the row is read, so it is told the key as the row stores
        it, not the caller's spelling of it, which the database may match
        regardless of case or padding; and never about a row the repos hide.
        Without a row, a create, it is told ``None``.
        """
        if row is not None and self._authorize is not None:
            yield from self._settle(row)
        pk = None if row is None else self._ops.pk_value(row)
        for asked in models:
            if not (yield from self._authorized(action, asked, pk)):
                return asked
        return None

    def _check_allowed(self, action: str, models: list[type], row: Any = None) -> Steps:
        denied = yield from self._denied(action, models, row)
        if denied is not None:
            self._authorize_denied(action, denied)

    def _upsert(
        self, payload: Any, cls: type, parent: _Parent | None
    ) -> Generator[Any, Any, tuple[Any, bool]]:
        model = cls.__orm_model__  # type: ignore[attr-defined]
        policy = cls.__upsert_policy__  # type: ignore[attr-defined]
        fields = _declared_fields(cls)
        where = self._where_values(payload, cls)
        query = dict(where)
        if parent is not None:
            query.update(self._ops.parent_scope(parent.instance, parent.spec))

        repo = self._repo(model)
        prefetched = self._take(self._find_key(repo, model, query))
        if prefetched is _UNKNOWN:
            found = yield self._ops.find(repo, model, query)
            found_its_own = _finds_its_own(repo)
        else:
            found = self._backend._single_upsert_match(model, prefetched)
            found_its_own = _finds_many_its_own(repo)
        if found is not None and found_its_own:
            # Every row a write finds goes through scope_query, the rows an
            # override of find_for_upsert finds included.
            owner, instance = yield from self._get(model, self._ops.pk_value(found))
        else:
            owner, instance = yield from self._owned(model, found)
        if instance is None:
            create = getattr(payload, "create", strawberry.UNSET)
            if not _is_set(create):
                sent = ", ".join(f"{name!r}: {quoted(v)}" for name, v in where.items())
                raise UpsertNotFoundError(
                    f"No {self._called(model, 'row')} matches {{{sent}}} and no "
                    f"create was sent"
                )
            seed = {name: value for name, value in where.items() if name != "id"}
            created = yield from self._create(create, fields["create"], parent, seed)
            return created, False

        models = yield from self._concerned(model, instance)
        yield from self._check_allowed("upsert", models, instance)
        yield from self._check_repos(models, "can_upsert", instance)
        yield self._repo(owner).on_match(instance, self._info)

        if policy["on_match"] == "UPDATE":
            update = getattr(payload, "update", strawberry.UNSET)
            if _is_set(update):
                yield from self._update(instance, update, fields["update"], models)
        elif policy["on_match"] == "APPEND":
            create = getattr(payload, "create", strawberry.UNSET)
            if _is_set(create):
                yield from self._append(instance, create, fields["create"], policy)
                yield from self._hand_over_inputs(
                    self._repo(owner), instance, create, fields["create"]
                )
        return instance, True

    def _create(
        self,
        payload: Any,
        cls: type,
        parent: _Parent | None,
        seed: dict[str, Any],
    ) -> Steps:
        model = cls.__orm_model__  # type: ignore[attr-defined]
        fields = _declared_fields(cls)
        data = {**seed, **_scalars(payload, cls)}
        linked: list[tuple[Any, Any, Any]] = []
        for name, spec in cls.__orm_relations__.items():  # type: ignore[attr-defined]
            value = getattr(payload, name, strawberry.UNSET)
            if spec.kind == "single" and _is_set(value):
                target, found = yield from self._link_target(value, fields[name])
                data[name] = target
                holder = None
                if found:
                    # Looked up now: once the row is written, it holds the target.
                    holder = yield from self._holder(model, spec, target)
                    if holder is not None and spec.relation_mode == "forward_fk":
                        # Building the row already lets the holder go.
                        yield from self._check_taken(model, spec, holder, target)
                        holder = None
                linked.append((spec, target, holder))
        if parent is not None:
            data.update(self._ops.parent_assignment(parent.instance, parent.spec))

        models = yield from self._concerned(model)
        yield from self._check_allowed("create", models)
        repo = self._repo(model)
        yield from self._settle_for(repo, "on_before_create", data)
        data = yield repo.on_before_create(data, self._info)
        self._check_makes_its_model(model, data)
        yield from self._check_repos(models, "can_create", data)
        instance = yield self._ops.create(repo, model, data)
        self._wrote(instance)
        for spec, target, holder in linked:
            targets = yield from self._concerned(spec.related_model, target)
            yield from self._check_repos(
                targets, "can_link", instance, spec.name, target
            )
            if holder is not None:
                yield from self._check_taken(model, spec, holder, target)
        self._after_write(repo.on_after_create, instance)
        yield from self._apply_to_many(instance, payload, cls, created=True)
        yield from self._hand_over_inputs(repo, instance, payload, cls)
        return instance

    def _hand_over_inputs(
        self, repo: AbstractRepo, instance: Any, payload: Any, cls: type
    ) -> Steps:
        """Give *repo* what *payload* sent for its inputs, once *instance* is written.

        Called for a row created or matched with ``onMatch: "APPEND"``, after
        the rows nested under it.
        """
        inputs = _inputs(payload, cls)
        if inputs:
            yield from self._settle_for(repo, "on_inputs", instance)
            yield repo.on_inputs(instance, inputs, self._info)

    def _update(
        self, instance: Any, payload: Any, cls: type, models: list[type]
    ) -> Steps:
        """Update *instance*, a row of *models* (see :meth:`_concerned`)."""
        model = cls.__orm_model__  # type: ignore[attr-defined]
        fields = _declared_fields(cls)
        owner = self._owner(model, instance)
        repo = self._repo(owner)
        data = yield repo.on_before_update(instance, _scalars(payload, cls), self._info)
        self._check_keeps_row(instance, data)
        yield from self._check_repos(models, "can_update", instance, data)
        for name, value in data.items():
            setattr(instance, name, value)

        replaced: list[Any] = []
        relinked = False
        for name, spec in cls.__orm_relations__.items():  # type: ignore[attr-defined]
            link = getattr(payload, name, strawberry.UNSET)
            if spec.kind != "single" or not _is_set(link):
                continue
            relinked = True
            target, found = yield from self._link_target(link, fields[name])
            previous = yield self._ops.load_attr(instance, name)
            if not self._same_row(previous, target):
                targets = yield from self._concerned(spec.related_model, target)
                yield from self._check_repos(
                    targets, "can_link", instance, name, target
                )
                if found:
                    holder = yield from self._holder(model, spec, target)
                    if holder is not None and not self._same_row(holder, instance):
                        yield from self._check_taken(model, spec, holder, target)
                if previous is not None:
                    held_by, previous, held = yield from self._let_go(
                        spec.related_model,
                        previous,
                        f"The {self._called(spec.related_model, 'row')} the link "
                        f"held cannot be let go of",
                    )
                    yield from self._check_repos(
                        held, "can_unlink", instance, name, previous
                    )
                    if spec.deletes_orphans:
                        yield from self._check_orphaned(held_by, previous, held)
                    elif self._on_replace(link, fields[name]) == "DELETE":
                        replaced.append((held_by, previous, held))
            setattr(instance, name, target)

        # Saved before the old targets go, so a cascade cannot take this row too.
        yield self._ops.save(repo, instance, data.keys())
        self._wrote(instance, data.keys(), relinked=relinked)
        for held_by, previous, held in replaced:
            yield from self._delete_replaced(held_by, previous, held)
        self._after_write(repo.on_after_update, instance)
        yield from self._apply_to_many(instance, payload, cls, created=False)
        return instance

    def _append(
        self, instance: Any, payload: Any, cls: type, policy: dict[str, Any]
    ) -> Steps:
        for name, spec in cls.__orm_relations__.items():  # type: ignore[attr-defined]
            if spec.kind != "single" or not _is_set(
                getattr(payload, name, strawberry.UNSET)
            ):
                continue
            if policy["on_match_links"] == "IGNORE":
                continue
            raise UpsertValidationError(
                f"{_type_name(cls)}.{name} cannot be applied to a matched "
                f"{self._called(type(instance), 'row')}: forward links are only "
                f"written when the row is created"
            )
        yield from self._apply_to_many(instance, payload, cls, created=False)

    def _apply_to_many(
        self, instance: Any, payload: Any, cls: type, *, created: bool
    ) -> Steps:
        fields = _declared_fields(cls)
        model = cls.__orm_model__  # type: ignore[attr-defined]
        for name, spec in cls.__orm_relations__.items():  # type: ignore[attr-defined]
            items = getattr(payload, name, strawberry.UNSET)
            if spec.kind != "many" or not _is_set(items):
                continue
            if created:
                self._ops.init_collection(instance, name)
            if items and spec.relation_mode == "reverse_fk":
                # The items are looked up, and written, under the row's key.
                yield from self._settle(instance)
            parent = _Parent(model, spec, instance)
            prefetched = yield from self._prefetch(parent, items, fields[name])
            for item in items:
                yield from self._apply_item(parent, item, fields[name])
            self._forget(prefetched)

    def _apply_item(self, parent: _Parent, item: Any, cls: type) -> Steps:
        operation, value = _selected_operation(item, cls)
        fields = _declared_fields(cls)
        model = cls.__orm_model__  # type: ignore[attr-defined]
        if operation == "create":
            child = yield from self._create(value, fields["create"], parent, {})
            yield from self._check_joined(parent, child)
        elif operation == "upsert":
            child, matched = yield from self._upsert(value, fields["upsert"], parent)
            if matched:
                yield from self._check_link(parent, child)
            else:
                yield from self._check_joined(parent, child)
        elif operation == "update":
            child = yield from self._update_by_id(value, fields["update"])
            yield from self._check_link(parent, child)
        else:
            pk = self._pk(value.id, model)
            owner, child, links = yield from self._member(parent, pk, model)
            models = yield from self._concerned(model, child)
            yield from self._check_allowed(operation, models, child)
            yield from self._remove_member(
                parent, operation, owner, child, models, links
            )
            return
        yield from self._link(parent, child)

    def _apply_plain_ref(self, parent: _Parent, operation: str, value: Any) -> Steps:
        model = parent.spec.related_model
        repo = self._repo(model)
        if operation == "create":
            models = yield from self._concerned(model)
            if (yield from self._denied("create", models)) is not None:
                return
            inputs = _inputs(value, type(value))
            data = {
                **{
                    name: sent
                    for name, sent in input_to_dict(value).items()
                    if name not in inputs
                },
                **self._ops.parent_assignment(parent.instance, parent.spec),
            }
            yield from self._settle_for(repo, "on_before_create", data)
            data = yield repo.on_before_create(data, self._info)
            self._check_makes_its_model(model, data)
            yield from self._check_repos(models, "can_create", data)
            child = yield self._ops.create(repo, model, data)
            self._wrote(child)
            self._after_write(repo.on_after_create, child)
            if inputs:
                yield from self._settle_for(repo, "on_inputs", child)
                yield repo.on_inputs(child, inputs, self._info)
            yield from self._check_joined(parent, child)
        elif operation == "update":
            data = input_to_dict(value)
            pk = self._pk(data.pop("id"), model)
            owner, child = yield from self._get(model, pk)
            if child is None:
                return
            models = yield from self._concerned(model, child)
            if (yield from self._denied("update", models, child)) is not None:
                return
            repo = self._repo(owner)
            data = yield repo.on_before_update(child, data, self._info)
            self._check_keeps_row(child, data)
            yield from self._check_repos(models, "can_update", child, data)
            yield from self._check_link(parent, child)
            if data:
                for name, field_value in data.items():
                    setattr(child, name, field_value)
                yield self._ops.save(repo, child, data.keys())
                self._wrote(child, data.keys())
                self._after_write(repo.on_after_update, child)
        else:
            pk = self._pk(value.id, model)
            owner, child, links = yield from self._member(parent, pk, model)
            models = yield from self._concerned(model, child)
            if (yield from self._denied(operation, models, child)) is not None:
                return
            yield from self._remove_member(
                parent, operation, owner, child, models, links
            )
            return
        yield from self._link(parent, child)

    def _check_joined(self, parent: _Parent, child: Any) -> Steps:
        """Ask whether *child*, created under *parent*, may join it.

        Through a many-to-many list ``can_create`` is not told the parent, so
        only ``can_link`` can refuse the row its place there.
        """
        models = yield from self._concerned(parent.spec.related_model, child)
        yield from self._check_repos(
            models, "can_link", parent.instance, parent.spec.name, child
        )

    def _check_link(self, parent: _Parent, child: Any) -> Steps:
        """Ask whether *child* may join *parent*, and leave the row it is under.

        That row's repos are asked too, as is ``authorize``: the move changes
        its list as much as *parent*'s.
        """
        models = yield from self._concerned(parent.spec.related_model, child)
        yield from self._check_repos(
            models, "can_link", parent.instance, parent.spec.name, child
        )
        previous = yield self._ops.previous_parent(parent.instance, parent.spec, child)
        if previous is not None:
            if parent.spec.link_is_key:
                model = self._owner(parent.spec.related_model, child)
                raise UpsertValidationError(
                    f"{self._relation(parent)} cannot take a "
                    f"{self._called(model, 'row')} from another row: its link to "
                    f"that row is its key, or picks its type"
                )
            _owner, previous, held = yield from self._let_go(
                type(previous),
                previous,
                self._taken(parent.spec.related_model, type(previous)),
            )
            yield from self._check_repos(
                [*models, *held], "can_unlink", previous, parent.spec.name, child
            )

    def _link(self, parent: _Parent, child: Any) -> Steps:
        """Link *child* into *parent*'s list, once asked to create its link row.

        A many-to-many list through a model of the app's own writes a row of
        that model, which its repos and ``authorize`` are asked about as for
        any create, unless the caller already sees one linking the two.
        """
        link = self._link_model(parent)
        if link is not None:
            yield from self._settle(parent.instance, child)
        if link is not None and not (yield from self._links(parent, child)):
            models = self._backend.models_inherited(link)
            yield from self._check_allowed("create", models)
            data = self._ops.link_values(parent.instance, parent.spec, child)
            yield from self._check_repos(models, "can_create", data)
        held = self._holds_key(parent, child)
        yield self._ops.link(parent.instance, parent.spec, child)
        if not held:
            self._relinked(parent, child)

    def _link_model(self, parent: _Parent) -> type | None:
        """The model *parent*'s link rows are rows of, if ``authorize`` or a repo has a say.

        Only a many-to-many list has link rows; an auto-created join table
        is no model of the app's, with no repo to ask.
        """
        if parent.spec.relation_mode != "many_to_many":
            return None
        link = self._ops.link_model(parent.instance, parent.spec)
        if link is None or not self._governed(link):
            return None
        return link

    def _links(
        self, parent: _Parent, child: Any
    ) -> Generator[Any, Any, list[Any] | None]:
        """The rows linking *child* into *parent*'s list, read through their repos.

        ``None`` when the repos hide one, as if the two were not linked.
        """
        link = self._link_model(parent)
        if link is None:
            return []
        visible = []
        for row in (yield self._ops.link_rows(parent.instance, parent.spec, child)):
            _owner, row = yield from self._get(link, self._ops.pk_value(row))
            if row is None:
                return None
            visible.append(row)
        return visible

    def _let_go(
        self, model: type, row: Any, refusal: str
    ) -> Generator[Any, Any, tuple[type, Any, list[type]]]:
        """*row*, a *model* row a write takes a link from, read through its repos.

        Returned with the model whose repo owns it and the models it is a
        row of (see :meth:`_concerned`). It was read off the link, so it is
        read again through each repo's ``scope_query``: one hiding it
        refuses the write with *refusal*, as ``authorize`` refusing to
        unlink it does.
        """
        if not self._governed(model):
            return type(row), row, []
        owner, visible = yield from self._get(model, self._ops.pk_value(row))
        if visible is None:
            raise PermissionError(refusal)
        models = yield from self._concerned(model, visible)
        yield from self._check_allowed("unlink", models, visible)
        return owner, visible, models

    def _taken(self, model: type, holder: type) -> str:
        """The refusal of a *model* row taken from a *holder* row the caller cannot see."""
        return (
            f"The {self._called(model, 'row')} cannot be taken from the "
            f"{self._called(holder, 'row')} that holds it"
        )

    def _holder(self, model: type, spec: Any, target: Any) -> Steps:
        """The *model* row a single link's *target* is taken from, if any.

        A reverse one-to-one moves its target: the foreign key is on the
        target, so pointing a row at it takes it from the row it pointed at.
        So does a forward link whose target holds one row back (``taken_from``):
        the ORM clears the key of the row that held it.
        """
        if spec.relation_mode != "reverse_fk" and spec.taken_from is None:
            return None
        return (yield self._ops.holder(model, spec, target))

    def _check_taken(self, model: type, spec: Any, holder: Any, target: Any) -> Steps:
        """Ask to take *target* from *holder*, the other *model* row linked to it."""
        if spec.relation_mode == "reverse_fk":
            _owner, holder, holders = yield from self._let_go(
                type(holder), holder, self._taken(spec.related_model, type(holder))
            )
            targets = yield from self._concerned(spec.related_model, target)
            yield from self._check_repos(
                [*targets, *holders], "can_unlink", holder, spec.name, target
            )
            return
        # The key is on the holder, which is written - or deleted, when the
        # target's relation deletes the row it lets go of - so it has to be a
        # row the caller could unlink by its key.
        owner, visible, holders = yield from self._let_go(
            type(holder),
            holder,
            f"{self._called(spec.related_model, 'Row')} "
            f"{self._ops.pk_value(target)!r} cannot be taken from the "
            f"{self._called(model, 'row')} it is linked from",
        )
        yield from self._check_repos(
            holders, "can_unlink", target, spec.taken_from, visible
        )
        if spec.orphans_holder:
            yield from self._check_orphaned(owner, visible, holders)

    def _member(
        self, parent: _Parent, pk: Any, model: type
    ) -> Generator[Any, Any, tuple[type, Any, list[Any]]]:
        """The *model* row *pk* names in *parent*'s list, if the caller sees it.

        Returned with its owner and the link rows holding it there (see
        :meth:`_links`).
        """
        owner, child = yield from self._get(model, pk)
        links: list[Any] | None = []
        if child is not None:
            is_member = yield self._ops.is_member(parent.instance, parent.spec, child)
            if is_member:
                links = yield from self._links(parent, child)
            if not is_member or links is None:
                child = None
        if child is None:
            raise UpsertNotFoundError(
                f"No {self._called(model, 'row')} {quoted(pk)} in {self._relation(parent)}"
            )
        return owner, child, links

    def _remove_member(
        self,
        parent: _Parent,
        operation: str,
        owner: type,
        child: Any,
        models: list[type],
        links: list[Any],
    ) -> Steps:
        if operation == "unlink":
            yield from self._check_repos(
                models, "can_unlink", parent.instance, parent.spec.name, child
            )
            for link in links:
                yield from self._check_deleted(type(link), link)
                yield from self._check_cascade(type(link), link)
            yield self._ops.unlink(parent.instance, parent.spec, child)
            self._relinked(parent, child)
        else:
            yield from self._delete_instance(owner, child, models, parent, links)

    def _delete_instance(
        self,
        model: type,
        instance: Any,
        models: list[type],
        parent: _Parent | None = None,
        links: Sequence[Any] = (),
    ) -> Steps:
        """Delete *instance*, a row of *models*, through *model*'s repo, which owns it.

        Callers read the row through :meth:`_get`, so that repo has seen it,
        and the *links* holding it in *parent*'s list through :meth:`_links`.
        """
        repo = self._repo(model)
        yield from self._check_repos(models, "can_delete", instance)
        yield from self._check_cascade(model, instance, links)
        yield repo.on_before_delete(instance, self._info)
        # A delete can cascade to any table, which nothing here follows.
        self._prefetched = _Prefetched(self._backend, self._ops)
        if parent is None or parent.spec.relation_mode == "reverse_fk":
            yield self._ops.delete(repo, instance)
        elif parent.spec.deletes_orphans:
            # Let go of first, the row would be deleted past a soft-deleting
            # ``_delete``, so its link rows go only once it is gone.
            yield self._ops.delete(repo, instance)
            yield self._ops.drop_link(parent.instance, parent.spec, instance)
        else:
            # Out of the join table first, so no link row outlives the row.
            yield self._ops.unlink(parent.instance, parent.spec, instance)
            yield self._ops.delete(repo, instance)

    def _check_cascade(
        self, model: type, instance: Any, links: Sequence[Any] = ()
    ) -> Steps:
        """Ask to delete each row deleting *instance*, a *model* row, deletes with it.

        The ORM's cascade, or a foreign key's ``ON DELETE CASCADE`` it knows
        of, takes rows other repos govern: each has to be one its repo shows
        the caller and lets it delete, and ``authorize`` lets go of, or the
        delete is refused. A cascade the ORM is not told of, declared in the
        database alone, is not seen. The *links* holding *instance* in the
        list it is deleted from go with it, whether a cascade takes them or
        the ORM unlinks it first; they were read through their repos.
        """
        checked = set()
        for link in links:
            yield from self._check_deleted(type(link), link)
            checked.add((type(link), self._ops.pk_value(link)))
        for row in (yield self._ops.cascaded(instance)):
            cascaded = type(row)
            pk = self._ops.pk_value(row)
            if (cascaded, pk) in checked or not self._governed(cascaded):
                continue
            _owner, visible = yield from self._get(cascaded, pk)
            if visible is None:
                raise PermissionError(
                    f"Deleting the {self._called(model, 'row')} would delete rows "
                    f"that cannot be deleted"
                )
            yield from self._check_deleted(cascaded, visible)

    def _check_deleted(self, model: type, row: Any) -> Steps:
        """Ask to delete *row*, a *model* row the caller sees, which a write deletes."""
        models = yield from self._concerned(model, row)
        yield from self._check_allowed("delete", models, row)
        yield from self._check_repos(models, "can_delete", row)

    def _governed(self, model: type) -> bool:
        """Whether ``authorize`` or a repo has a say on a write of a *model* row."""
        if self._authorize is not None:
            return True
        return any(
            self._backend.get_repo(governed) is not None
            for governed in (model, *self._backend.classes_holding(model))
        )

    def _delete_replaced(self, model: type, previous: Any, models: list[type]) -> Steps:
        """Delete *previous*, a link's old target and a row of *models*, if allowed.

        It was read through the repos of *models* as the link let go of it
        (see :meth:`_let_go`), and *model*'s owns it. An ``authorize`` that
        denies its deletion leaves it unlinked but in place, and the caller
        is told nothing.
        """
        if (yield from self._denied("delete", models, previous)) is None:
            yield from self._delete_instance(model, previous, models)

    def _check_orphaned(self, model: type, previous: Any, models: list[type]) -> Steps:
        """Ask to delete *previous*, a link's old target the ORM deletes once let go of.

        The cascade deletes it as the row is saved, whatever ``onReplace``
        says, so it cannot be left in place: re-pointing the link is refused
        unless the caller could delete the target by its key. It was read
        through the repos of *models* as the link let go of it (see
        :meth:`_let_go`), and *model*'s owns it.
        """
        yield from self._check_allowed("delete", models, previous)
        yield from self._check_repos(models, "can_delete", previous)
        yield from self._check_cascade(model, previous)
        yield self._repo(model).on_before_delete(previous, self._info)

    def _update_by_id(self, payload: Any, cls: type) -> Steps:
        model = cls.__orm_model__  # type: ignore[attr-defined]
        pk = self._pk(payload.id, model)
        _owner, instance = yield from self._get(model, pk)
        if instance is None:
            raise UpsertNotFoundError(f"No {self._called(model, 'row')} {quoted(pk)}")
        models = yield from self._concerned(model, instance)
        yield from self._check_allowed("update", models, instance)
        return (yield from self._update(instance, payload, cls, models))

    def _link_target(
        self, link: Any, cls: type
    ) -> Generator[Any, Any, tuple[Any, bool]]:
        """The row a single link points at, and whether it existed before."""
        operation, value = _selected_operation(link, cls)
        fields = _declared_fields(cls)
        if operation == "create":
            return (yield from self._create(value, fields["create"], None, {})), False
        if operation == "upsert":
            return (yield from self._upsert(value, fields["upsert"], None))
        return (yield from self._update_by_id(value, fields["update"])), True

    def _same_row(self, previous: Any, target: Any) -> bool:
        if previous is None:
            return False
        if previous is target:
            return True
        pending = self._ops.is_pending
        # A row not written yet is no other row.
        return not (pending(previous) or pending(target)) and (
            self._ops.pk_value(previous) == self._ops.pk_value(target)
        )

    def _on_replace(self, link: Any, cls: type) -> str:
        sent = getattr(link, "on_replace", strawberry.UNSET)
        if _is_set(sent):
            return getattr(sent, "value", sent)
        return cls.__relation_policy__["default_on_replace"]  # type: ignore[attr-defined]


class _Prefetched:
    """Rows read for a list's items before each is reached, by lookup.

    Indexed by the row each holds and by the fields each lookup is on, so
    a write forgets what it can have changed without going through them all.
    """

    def __init__(self, backend: Any, ops: Any) -> None:
        self._backend = backend
        self._ops = ops
        self._families: dict[type, type] = {}
        self._rows: dict[tuple[Any, ...], list[Any]] = {}
        self._by_row: dict[tuple[type, Any], set[tuple[Any, ...]]] = {}
        self._by_key: dict[tuple[type, Any], set[tuple[Any, ...]]] = {}
        self._by_shape: dict[
            tuple[type, tuple[str, ...]], dict[tuple[Any, ...], set[tuple[Any, ...]]]
        ] = {}

    def __bool__(self) -> bool:
        return bool(self._rows)

    def __contains__(self, key: object) -> bool:
        return key in self._rows

    def get(self, key: tuple[Any, ...], default: Any = None) -> Any:
        return self._rows.get(key, default)

    def family(self, model: type) -> type:
        """The base of *model*'s hierarchy, whose table every row of it is in."""
        found = self._families.get(model)
        if found is None:
            found = self._families[model] = self._backend.models_inherited(model)[0]
        return found

    def _pk(self, row: Any) -> Any:
        if self._ops.is_pending(row):
            return None
        try:
            return self._ops.pk_value(row)
        except TypeError:  # an SQLAlchemy row not flushed yet has no key
            return None

    def _indexes(
        self, key: tuple[Any, ...], rows: list[Any]
    ) -> Iterator[set[tuple[Any, ...]]]:
        family = self.family(key[1])
        for row in rows:
            yield self._by_row.setdefault((family, self._pk(row)), set())
        if key[0] == "get":
            yield self._by_key.setdefault((family, key[2]), set())
        else:
            fields = key[4]
            shape = tuple(name for name, _value in fields)
            by_values = self._by_shape.setdefault((family, shape), {})
            yield by_values.setdefault(loose_key(v for _n, v in fields), set())

    def put(self, key: tuple[Any, ...], rows: list[Any]) -> None:
        self.pop(key, None)
        self._rows[key] = rows
        for index in self._indexes(key, rows):
            index.add(key)

    def pop(self, key: tuple[Any, ...], default: Any) -> Any:
        rows = self._rows.pop(key, _UNKNOWN)
        if rows is _UNKNOWN:
            return default
        for index in self._indexes(key, rows):
            index.discard(key)
        return rows

    def _drop(self, keys: Iterable[tuple[Any, ...]]) -> None:
        for key in list(keys):
            self.pop(key, None)

    def wrote(
        self, instance: Any, names: Iterable[str] | None, *, relinked: bool
    ) -> None:
        """Forget the rows read for lookups writing *instance* can have changed.

        Those holding the row itself; for a created row, a key it takes; and
        each lookup on fields the write set that the row now holds the values
        of, compared as :func:`loose_key` compares them. A row not holding a
        field's value yet, or *relinked*, is taken to match.
        """
        family = self.family(type(instance))
        pk = self._pk(instance)
        if pk is not None:
            self._drop(self._by_row.get((family, pk), ()))
            if names is None:
                self._drop(self._by_key.get((family, pk), ()))
        elif names is None:
            # A row created without its key yet may take any key no row held.
            for (held_by, _pk), keys in list(self._by_key.items()):
                if held_by is family:
                    self._drop([key for key in keys if not self._rows.get(key)])
        changed = None if names is None else set(names)
        for (held_by, shape), by_values in list(self._by_shape.items()):
            if held_by is not family:
                continue
            if changed is not None and not relinked and not changed.intersection(shape):
                continue
            values = None if relinked else self._values(instance, shape)
            if values is None:
                for keys in list(by_values.values()):
                    self._drop(keys)
            else:
                self._drop(by_values.get(loose_key(values), ()))

    def _values(self, instance: Any, shape: tuple[str, ...]) -> list[Any] | None:
        """What *instance* holds for *shape*'s fields; ``None`` if it lacks any."""
        values = [
            self._pk(instance) if name == "id" else getattr(instance, name, None)
            for name in shape
        ]
        return None if any(value is None for value in values) else values


def _hashable(value: Any) -> bool:
    try:
        hash(value)
    except TypeError:
        return False
    return True


def _chunks(items: list[Any], size: int) -> Iterator[list[Any]]:
    size = max(1, size)
    for start in range(0, len(items), size):
        yield items[start : start + size]
