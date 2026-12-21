"""Mutation helpers and recursive node mutation factories."""

from __future__ import annotations

import dataclasses
import hashlib
import typing
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import Enum
from types import UnionType
from typing import Any, Literal

import strawberry
from strawberry import relay


def make_ref_type(
    model: type,
    *,
    create: type | None = None,
    update: type | None | Literal[False] = None,
    upsert: type | None = None,
    unlink: bool = False,
    delete: bool = False,
    name: str | None = None,
    descriptions: dict[str, str] | None = None,
) -> type:
    """Generate a ``@oneOf`` input type for managing a related list.

    The returned Strawberry input has up to five ``@oneOf`` variants:
    - ``update`` (default): link an existing object by ID, optionally updating
      its fields.  When no *update* type is provided a minimal ``{id: ID}``
      link-only type is generated automatically.  Pass ``update=False`` to omit.
    - ``create`` (opt-in): create a new object inline.
    - ``upsert`` (opt-in): create-or-update by configured ``where`` fields.
    - ``unlink`` (opt-in): remove an existing object from the relation.
    - ``delete`` (opt-in): hard-delete an existing object.

    ``descriptions`` maps variant names to GraphQL field descriptions.
    """
    type_name = name or f"{model.__name__}Ref"
    descriptions = descriptions or {}
    annotations: dict[str, Any] = {}
    defaults: dict[str, Any] = {}

    def unset(variant: str) -> Any:
        if variant in descriptions:
            return strawberry.field(
                default=strawberry.UNSET, description=descriptions[variant]
            )
        return strawberry.UNSET

    if create is not None:
        annotations["create"] = create | None
        defaults["create"] = unset("create")

    if update is not False:
        if update is None:
            update = _make_id_only_input(f"{type_name}LinkInput")
        annotations["update"] = update | None
        defaults["update"] = unset("update")

    if upsert is not None:
        annotations["upsert"] = upsert | None
        defaults["upsert"] = unset("upsert")

    if unlink:
        unlink_type = _make_id_only_input(f"{type_name}UnlinkInput")
        annotations["unlink"] = unlink_type | None
        defaults["unlink"] = strawberry.UNSET

    if delete:
        delete_type = _make_id_only_input(f"{type_name}DeleteInput")
        annotations["delete"] = delete_type | None
        defaults["delete"] = strawberry.UNSET

    if not annotations:
        raise ValueError(f"Ref type {type_name} requires at least one operation")

    ns: dict[str, Any] = {"__annotations__": annotations, **defaults}
    cls = type(type_name, (), ns)
    return strawberry.input(cls, one_of=True)


def _make_id_only_input(name: str) -> type:
    ns: dict[str, Any] = {
        "__annotations__": {"id": strawberry.ID},
    }
    cls = type(name, (), ns)
    return strawberry.input(cls)


def _model_key(model: type) -> str:
    return model.__name__[:1].lower() + model.__name__[1:]


def _takes_null(annotation: Any) -> bool:
    """Whether *annotation* is ``T | None``, a field a client may leave out."""
    union = typing.get_origin(annotation) in (typing.Union, UnionType)
    return union and type(None) in typing.get_args(annotation)


_PROJECT_UNBOUNDED = "__unbounded__"
_PROJECT_SHALLOW = "__shallow__"
_PROJECT_LEAF = "__leaf__"


@strawberry.enum
class RelationRemovalPolicy(Enum):
    DISCONNECT = "DISCONNECT"
    DELETE = "DELETE"


@dataclass(frozen=True)
class RelationSpec:
    name: str
    related_model: type
    kind: Literal["single", "many"]
    relation_mode: Literal["forward_fk", "reverse_fk", "many_to_many"]
    fk_column: str | None = None
    remote_attr: str | None = None
    nullable: bool = True
    #: The ORM deletes a row this relation lets go of (SQLAlchemy's
    #: ``delete-orphan`` cascade), so letting go of one is deleting it.
    deletes_orphans: bool = False
    #: A forward link to a row whose own relation back holds one row at most
    #: (SQLAlchemy's ``uselist=False``): that relation's name. Linking a row
    #: takes it from the row that held it, whose key the ORM clears.
    taken_from: str | None = None
    #: The ``taken_from`` relation deletes the row it lets go of.
    orphans_holder: bool = False
    #: A reverse link whose foreign key is also the related row's primary key:
    #: moving a row to another parent gives it that parent's row's key.
    link_is_key: bool = False
    #: A reverse link: the related row's own link back, which a row created
    #: through this relation is given by its parent, so need not be sent.
    back_link: str | None = None


@dataclass(frozen=True)
class OpFields:
    """Scalar allowlist for a write op. ``fields is None`` means all eligible scalars."""

    fields: tuple[str, ...] | None = None


OnMatch = Literal["UPDATE", "IGNORE", "APPEND"]
OnMatchLinks = Literal["ERROR", "IGNORE"]


@dataclass(frozen=True)
class RelationPolicy:
    # Fields added after the first release stay out of ``repr``: the repr feeds
    # the hashed suffix of every unnamed generated type, so adding one to it
    # would rename those types. ``_project_signature`` adds them back only when
    # they are set.
    on_replace_options: tuple[str, ...] | None = None
    create: OpFields | None = None
    update: OpFields | None = None
    upsert_where: tuple[str, ...] | None = None
    upsert_where_optional: bool = False
    unlink: bool = False
    delete: bool = False
    explicit_ops: bool = False
    name: str | None = dataclasses.field(default=None, repr=False)
    immutable: bool = dataclasses.field(default=False, repr=False)
    on_match: OnMatch | None = dataclasses.field(default=None, repr=False)
    on_match_links: OnMatchLinks | None = dataclasses.field(default=None, repr=False)
    max_visits: int | None = dataclasses.field(default=None, repr=False)
    #: ``_meta.inputs``: create inputs that are no column, as ``(name, type)``.
    inputs: tuple[tuple[str, Any], ...] = dataclasses.field(default=(), repr=False)

    @property
    def effective_on_match(self) -> OnMatch:
        if self.on_match is not None:
            return self.on_match
        if self.immutable:
            return "APPEND"
        return "UPDATE" if self.offers("update") else "IGNORE"

    @property
    def effective_on_match_links(self) -> OnMatchLinks:
        return self.on_match_links or "ERROR"

    def offers(self, operation: str) -> bool:
        """Whether any input this projection shapes may offer *operation*.

        A projection naming none of the operations offers ``create`` and
        ``update`` (``create`` alone when immutable). One naming any offers
        only those it names, whichever arm would reach the others: an
        ``upsert`` creates only where ``create`` is named, and updates only
        where ``update`` is.
        """
        if not self.explicit_ops:
            return operation == "create" or (
                operation == "update" and not self.immutable
            )
        return {
            "create": self.create is not None,
            "update": self.update is not None,
            "upsert": self.upsert_where is not None,
            "unlink": self.unlink,
            "delete": self.delete,
        }[operation]

    @property
    def match_rules_configured(self) -> bool:
        return self.immutable or self.on_match is not None

    def insert_only_signature(self) -> tuple[Any, ...] | None:
        values = (self.immutable, self.on_match, self.on_match_links, self.max_visits)
        if values == (False, None, None, None):
            return None
        return values


_OP_META_KEYS = frozenset({"create", "update", "upsert", "unlink", "delete"})
_ON_MATCH_OPTIONS = ("UPDATE", "IGNORE", "APPEND")
_ON_MATCH_LINKS_OPTIONS = ("ERROR", "IGNORE")
_MATCH_BEHAVIOUR = {
    "UPDATE": "A matched row is updated from `update`.",
    "IGNORE": (
        "Matched rows are not modified, and nothing nested under them is applied."
    ),
    "APPEND": "Matched rows are not modified; nested rows are appended.",
}


class MutationNamespace:
    """Build catch-all graph mutations from the registered ORM types."""

    def __init__(self, backend: Any) -> None:
        self._backend = backend
        self._relation_cache: dict[type, dict[str, RelationSpec]] = {}
        self._create_inputs: dict[tuple[type, Any, str | None], type] = {}
        self._update_inputs: dict[tuple[type, Any, bool], type] = {}
        self._upsert_inputs: dict[tuple[type, Any, str | None, str | None], type] = {}
        self._where_inputs: dict[tuple[type, Any], type] = {}
        self._single_ops: dict[tuple[type, str | None, str, Any], type] = {}
        self._list_ops: dict[tuple[type, str | None, str, Any], type] = {}
        self._root_create_inputs: dict[tuple[tuple[type, Any], ...], type] = {}
        self._root_update_inputs: dict[tuple[tuple[type, Any], ...], type] = {}

    def _normalize_enum_options(
        self,
        value: Any,
        *,
        allowed: tuple[str, ...],
        field_name: str,
        model_name: str,
    ) -> tuple[str, ...]:
        if isinstance(value, str):
            options = (value,)
        elif isinstance(value, (list, tuple)):
            options = tuple(value)
        else:
            raise ValueError(
                f"_meta.{field_name} for {model_name} must be a string or list of strings"
            )

        if not options:
            raise ValueError(f"_meta.{field_name} for {model_name} cannot be empty")

        invalid = [option for option in options if option not in allowed]
        if invalid:
            raise ValueError(
                f"Invalid _meta.{field_name} value(s) for {model_name}: "
                f"{', '.join(invalid)}"
            )

        deduped: list[str] = []
        for option in options:
            if option not in deduped:
                deduped.append(option)
        return tuple(deduped)

    def _default_option(self, options: tuple[str, ...], preferred: str) -> str:
        return preferred if preferred in options else options[0]

    def create_node_input(
        self,
        *,
        models: Iterable[type] | None = None,
        project: dict[str, Any] | None = None,
        name: str | None = None,
    ) -> type:
        selected_models = self._resolve_root_models(models)
        root_projects = self._normalize_root_project(selected_models, project)
        return self._root_input_type(
            "create", selected_models, root_projects, name=name
        )

    def update_node_input(
        self,
        *,
        models: Iterable[type] | None = None,
        project: dict[str, Any] | None = None,
        name: str | None = None,
    ) -> type:
        selected_models = self._resolve_root_models(models)
        root_projects = self._normalize_root_project(selected_models, project)
        return self._root_input_type(
            "update", selected_models, root_projects, name=name
        )

    def upsert_node_input(
        self,
        *,
        model: type,
        project: dict[str, Any],
        name: str | None = None,
    ) -> type:
        """Build a ``{where, create, update}`` input that upserts one *model* row.

        ``project`` is a model projection whose ``_meta.upsert.where`` names the
        match fields; ``create`` and ``update`` are there where it names them.
        A projection that sets ``_meta.name`` names its types after it
        (``<name>Create``, ``<name>Where``, ...) and may be reused, including
        recursively, wherever that model appears.
        """
        normalized = self._normalize_model_project(model, project)
        if not isinstance(normalized, dict) or normalized["_meta"].upsert_where is None:
            raise ValueError(
                f"upsert_node_input() for {model.__name__} requires _meta.upsert.where"
            )
        return self._upsert_input(model, normalized, name=name)

    def _resolve_root_models(self, models: Iterable[type] | None) -> tuple[type, ...]:
        if models is not None:
            return tuple(models)

        resolved = []
        for model, graphql_type in self._backend._graphql_type_registry.items():
            if issubclass(graphql_type, relay.Node):
                resolved.append(model)

        if not resolved:
            raise ValueError(
                "create_node_input()/update_node_input() require at least one "
                "registered orm.type(...) that subclasses strawberry.relay.Node"
            )

        return tuple(sorted(resolved, key=lambda model: model.__name__))

    def _normalize_root_project(
        self,
        models: tuple[type, ...],
        project: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if project is None:
            return {_model_key(model): _PROJECT_UNBOUNDED for model in models}

        if not isinstance(project, dict):
            raise ValueError("project must be a dict keyed by root model names")

        model_by_key = {_model_key(model): model for model in models}
        unknown = sorted(set(project) - set(model_by_key))
        if unknown:
            raise ValueError(
                f"Unknown root model key(s) in project: {', '.join(unknown)}"
            )

        normalized: dict[str, Any] = {}
        for key, model in model_by_key.items():
            if key not in project:
                normalized[key] = _PROJECT_SHALLOW
                continue
            normalized[key] = self._normalize_model_project(model, project[key])

        return normalized

    def _normalize_model_project(
        self, model: type, project: Any, memo: dict[int, Any] | None = None
    ) -> Any:
        if project in (_PROJECT_UNBOUNDED, _PROJECT_SHALLOW, _PROJECT_LEAF):
            return project
        if not isinstance(project, dict):
            raise ValueError(
                f"Project for model {model.__name__} must be a dict of relation names"
            )
        if not project:
            return {"_meta": RelationPolicy(), "relations": {}}

        memo = {} if memo is None else memo
        if id(project) in memo:
            normalized = memo[id(project)]
            if normalized["_meta"] is None:
                raise ValueError(
                    f"Recursive project for model {model.__name__} requires _meta.name"
                )
            return normalized

        relation_specs = self._relation_specs(model)
        meta = project.get("_meta", {})
        if meta is not None and not isinstance(meta, dict):
            raise ValueError(f"_meta for model {model.__name__} must be a dict")

        policy = self._normalize_relation_policy(model, meta or {})
        normalized: dict[str, Any] = {
            "_meta": policy if policy.name is not None else None,
            "relations": {},
        }
        memo[id(project)] = normalized
        for relation_name, nested_project in project.items():
            if relation_name == "_meta":
                continue
            if relation_name not in relation_specs:
                raise ValueError(
                    f"Unknown relation '{relation_name}' in project for model "
                    f"{model.__name__}"
                )
            normalized["relations"][relation_name] = self._normalize_model_project(
                relation_specs[relation_name].related_model,
                nested_project,
                memo,
            )
        normalized["_meta"] = policy
        return normalized

    def _normalize_relation_policy(
        self, model: type, meta: dict[str, Any]
    ) -> RelationPolicy:
        allowed_meta_keys = {
            "onReplace",
            "name",
            "immutable",
            "maxVisits",
            "inputs",
            *_OP_META_KEYS,
        }
        unknown_meta_keys = sorted(set(meta) - allowed_meta_keys)
        if unknown_meta_keys:
            raise ValueError(
                f"Unknown _meta key(s) for model {model.__name__}: "
                f"{', '.join(unknown_meta_keys)}"
            )

        immutable = meta.get("immutable", False)
        if not isinstance(immutable, bool):
            raise ValueError(f"_meta.immutable for {model.__name__} must be a boolean")
        if immutable:
            conflicting = [
                key
                for key in ("update", "unlink", "delete", "onReplace")
                if key in meta
            ]
            if conflicting:
                raise ValueError(
                    f"_meta.immutable for {model.__name__} cannot be combined with "
                    f"{', '.join(conflicting)}"
                )

        max_visits = meta.get("maxVisits")
        if max_visits is not None and (
            isinstance(max_visits, bool)
            or not isinstance(max_visits, int)
            or max_visits < 1
        ):
            raise ValueError(
                f"_meta.maxVisits for {model.__name__} must be a positive integer"
            )

        explicit_ops = bool(set(meta) & _OP_META_KEYS)
        on_replace_options: tuple[str, ...] | None = None
        if "onReplace" in meta:
            on_replace_options = self._normalize_enum_options(
                meta["onReplace"],
                allowed=("DISCONNECT", "DELETE"),
                field_name="onReplace",
                model_name=model.__name__,
            )

        create = (
            self._normalize_op_fields(meta["create"], model=model, field_name="create")
            if "create" in meta
            else None
        )
        update = (
            self._normalize_op_fields(meta["update"], model=model, field_name="update")
            if "update" in meta
            else None
        )

        name = meta.get("name")
        if name is not None and (not isinstance(name, str) or not name):
            raise ValueError(
                f"_meta.name for {model.__name__} must be a non-empty string"
            )

        upsert_where: tuple[str, ...] | None = None
        upsert_where_optional = False
        on_match: OnMatch | None = None
        on_match_links: OnMatchLinks | None = None
        if "upsert" in meta:
            upsert_cfg = meta["upsert"]
            if not isinstance(upsert_cfg, dict):
                raise ValueError(
                    f"_meta.upsert for {model.__name__} must be a dict with 'where'"
                )
            unknown_upsert = sorted(
                set(upsert_cfg) - {"where", "optional", "onMatch", "onMatchLinks"}
            )
            if unknown_upsert:
                raise ValueError(
                    f"Unknown _meta.upsert key(s) for {model.__name__}: "
                    f"{', '.join(unknown_upsert)}"
                )
            if "where" not in upsert_cfg:
                for key in ("onMatch", "onMatchLinks"):
                    if key in upsert_cfg:
                        raise ValueError(
                            f"_meta.upsert.{key} for {model.__name__} requires "
                            f"_meta.upsert.where"
                        )
                raise ValueError(
                    f"_meta.upsert for {model.__name__} requires a non-empty 'where'"
                )
            on_match, on_match_links = self._normalize_match_rules(
                model, meta, upsert_cfg, immutable=immutable
            )
            optional = upsert_cfg.get("optional", False)
            if not isinstance(optional, bool):
                raise ValueError(
                    f"_meta.upsert.optional for {model.__name__} must be a boolean"
                )
            upsert_where_optional = upsert_cfg["where"] is True or optional
            upsert_where = (
                self._all_where_fields(model)
                if upsert_cfg["where"] is True
                else self._normalize_where_fields(upsert_cfg["where"], model=model)
            )

        unlink = self._normalize_bool_op(meta, "unlink", model.__name__)
        delete = self._normalize_bool_op(meta, "delete", model.__name__)

        policy = RelationPolicy(
            on_replace_options=on_replace_options,
            create=create,
            update=update,
            upsert_where=upsert_where,
            upsert_where_optional=upsert_where_optional,
            unlink=unlink,
            delete=delete,
            explicit_ops=explicit_ops,
            name=name,
            immutable=immutable,
            on_match=on_match,
            on_match_links=on_match_links,
            max_visits=max_visits,
        )
        if "inputs" not in meta:
            return policy
        if not policy.offers("create"):
            raise ValueError(
                f"_meta.inputs for {model.__name__} requires a create operation: "
                f"they are fields of its create input"
            )
        return dataclasses.replace(
            policy, inputs=self._normalize_inputs(meta["inputs"], model=model)
        )

    def _normalize_inputs(
        self, value: Any, *, model: type
    ) -> tuple[tuple[str, Any], ...]:
        if not isinstance(value, dict) or not value:
            raise ValueError(
                f"_meta.inputs for {model.__name__} must be a non-empty dict of "
                f"field names to input types"
            )
        for name, annotation in value.items():
            if not isinstance(name, str) or not name.isidentifier():
                raise ValueError(
                    f"_meta.inputs for {model.__name__}: {name!r} is not a "
                    f"valid field name"
                )
            if annotation is None or isinstance(annotation, str):
                raise ValueError(
                    f"_meta.inputs.{name} for {model.__name__} must be a type, "
                    f"such as a strawberry.input class"
                )
        # Sent alongside the model's own fields, one of the same name would be
        # read as both; a column is offered through _meta.create instead.
        taken = (
            {name for name, *_ in self._backend._introspect_model(model)}
            | set(self._relation_specs(model))
            | self._backend._row_keys(model)
            | {"id"}
        )
        clashing = sorted(set(value) & taken)
        if clashing:
            raise ValueError(
                f"_meta.inputs for {model.__name__} names {', '.join(clashing)}, "
                f"which {model.__name__} has as a field; declare only inputs "
                f"that are no column or relation of it"
            )
        return tuple(value.items())

    def _normalize_match_rules(
        self,
        model: type,
        meta: dict[str, Any],
        upsert_cfg: dict[str, Any],
        *,
        immutable: bool,
    ) -> tuple[OnMatch | None, OnMatchLinks | None]:
        on_match = upsert_cfg.get("onMatch")
        if on_match is not None and on_match not in _ON_MATCH_OPTIONS:
            raise ValueError(
                f"_meta.upsert.onMatch for {model.__name__} must be one of "
                f"{', '.join(_ON_MATCH_OPTIONS)}"
            )
        if on_match == "UPDATE":
            if immutable:
                raise ValueError(
                    f"_meta.upsert.onMatch 'UPDATE' for {model.__name__} cannot be "
                    f"combined with _meta.immutable"
                )
            if "update" not in meta:
                raise ValueError(
                    f"_meta.upsert.onMatch 'UPDATE' for {model.__name__} requires "
                    f"_meta.update"
                )

        on_match_links = upsert_cfg.get("onMatchLinks")
        if on_match_links is not None:
            if on_match_links not in _ON_MATCH_LINKS_OPTIONS:
                raise ValueError(
                    f"_meta.upsert.onMatchLinks for {model.__name__} must be one of "
                    f"{', '.join(_ON_MATCH_LINKS_OPTIONS)}"
                )
            effective = on_match or ("APPEND" if immutable else "UPDATE")
            if effective != "APPEND":
                raise ValueError(
                    f"_meta.upsert.onMatchLinks for {model.__name__} only applies "
                    f"when onMatch is APPEND"
                )
        return on_match, on_match_links

    def _normalize_bool_op(
        self, meta: dict[str, Any], field_name: str, model_name: str
    ) -> bool:
        if field_name not in meta:
            return False
        if meta[field_name] is not True:
            raise ValueError(
                f"_meta.{field_name} for {model_name} must be True when present"
            )
        return True

    def _normalize_op_fields(
        self, value: Any, *, model: type, field_name: str
    ) -> OpFields:
        if value is True:
            return OpFields(fields=None)
        if isinstance(value, list):
            names = tuple(value)
            if not all(isinstance(name, str) for name in names):
                raise ValueError(
                    f"_meta.{field_name} for {model.__name__} must be True or a "
                    f"list of field name strings"
                )
            eligible = self._eligible_scalar_names(model, include=names)
            unknown = sorted(set(names) - eligible)
            if unknown:
                raise ValueError(
                    f"Unknown field(s) in _meta.{field_name} for {model.__name__}: "
                    f"{', '.join(unknown)}"
                )
            self._refuse_hidden(model, names, f"_meta.{field_name}")
            return OpFields(fields=names)
        raise ValueError(
            f"_meta.{field_name} for {model.__name__} must be True or a list of "
            f"field name strings"
        )

    def _normalize_where_fields(self, value: Any, *, model: type) -> tuple[str, ...]:
        if isinstance(value, str):
            names = (value,)
        elif isinstance(value, list):
            names = tuple(value)
        else:
            raise ValueError(
                f"_meta.upsert.where for {model.__name__} must be True, a string or "
                f"list of strings"
            )
        if not names:
            raise ValueError(f"_meta.upsert.where for {model.__name__} cannot be empty")
        if not all(isinstance(name, str) for name in names):
            raise ValueError(
                f"_meta.upsert.where for {model.__name__} must be True, a string or "
                f"list of field name strings"
            )
        eligible = self._eligible_scalar_names(model, include=names) | {"id"}
        unknown = sorted(set(names) - eligible)
        if unknown:
            raise ValueError(
                f"Unknown field(s) in _meta.upsert.where for {model.__name__}: "
                f"{', '.join(unknown)}"
            )
        self._refuse_hidden(model, names, "_meta.upsert.where")
        deduped: list[str] = []
        for name in names:
            if name not in deduped:
                deduped.append(name)
        return tuple(deduped)

    def _all_where_fields(self, model: type) -> tuple[str, ...]:
        eligible = self._eligible_scalar_names(model) - self._hidden_fields(model)
        return ("id",) + tuple(
            field_name
            for field_name, _type, is_relation, _related in self._backend._introspect_model(
                model
            )
            if not is_relation and field_name in eligible
        )

    def _hidden_fields(self, model: type) -> set[str]:
        """Columns the model's GraphQL type excludes, which no input may write."""
        return self._backend._excluded_columns(model)

    def _refuse_hidden(self, model: type, names: tuple[str, ...], key: str) -> None:
        hidden = sorted(self._hidden_fields(model) & set(names))
        if hidden:
            raise ValueError(
                f"{key} for {model.__name__} names {hidden}, which the GraphQL "
                f"type for {model.__name__} excludes. Hiding a column from reads "
                f"leaves it writable unless the input leaves it out too; remove "
                f"it from {key}."
            )

    def _register_input(
        self, model: type, cls: type, annotations: dict[str, Any]
    ) -> None:
        """Let a type declared later refuse to exclude what *cls* writes.

        That is its columns, its relations, and the foreign key column each
        single link sets.
        """
        relations = getattr(cls, "__orm_relations__", {})
        inputs = set(cls.__orm_inputs__)  # type: ignore[attr-defined]
        written = (set(annotations) - inputs).union(
            *(self._written_by(spec) for spec in relations.values())
        )
        self._backend._input_registry.setdefault(model, []).append(
            (cls.__name__, written - {"id"}, "write")
        )

    @staticmethod
    def _written_by(spec: RelationSpec) -> set[str]:
        """The relation's name and, for a single link, the column it sets."""
        names = {spec.name}
        if spec.fk_column is not None and spec.relation_mode == "forward_fk":
            names.add(spec.fk_column)
        return names

    def _eligible_scalar_names(
        self, model: type, *, include: tuple[str, ...] | None = None
    ) -> set[str]:
        relation_specs = self._relation_specs(model)
        excluded_scalar_fields = {
            spec.fk_column
            for spec in relation_specs.values()
            if spec.fk_column is not None and spec.relation_mode == "forward_fk"
        } | self._backend._generic_key_columns(model)
        row_keys = self._backend._row_keys(model)
        names: set[str] = set()
        for (
            field_name,
            _field_type,
            is_relation,
            related,
        ) in self._backend._introspect_model(model):
            if is_relation:
                continue
            if field_name in excluded_scalar_fields:
                continue
            if self._backend._is_forward_fk_attname_field(is_relation, related):
                continue
            if field_name in row_keys:
                continue
            if self._backend._exclude_generated_sensitive_field(field_name, include):
                continue
            names.add(field_name)
        return names

    def _policy_from_project(self, project: Any) -> RelationPolicy:
        if project in (_PROJECT_UNBOUNDED, _PROJECT_SHALLOW, _PROJECT_LEAF):
            return RelationPolicy()
        return project["_meta"]

    def _op_fields_for(
        self, project: Any, operation: str, model: type | None = None
    ) -> OpFields:
        if operation not in ("create", "update"):
            raise ValueError(f"Unsupported operation for field allowlist: {operation}")
        policy = self._policy_from_project(project)
        if not policy.offers(operation):
            model_name = model.__name__ if model is not None else "this model"
            raise ValueError(
                f"{operation.capitalize()} fields were requested for {model_name}, "
                f"whose projection has no {operation} operation"
            )
        fields = policy.create if operation == "create" else policy.update
        return OpFields(fields=None) if fields is None else fields

    def _enabled_ops(
        self, policy: RelationPolicy, *, kind: Literal["single", "many"]
    ) -> set[str]:
        enabled = {operation for operation in _OP_META_KEYS if policy.offers(operation)}
        if kind == "single" and enabled & {"unlink", "delete"}:
            raise ValueError(
                "unlink/delete are only valid on list (to-many) relation _meta"
            )
        return enabled

    def _project_signature(self, project: Any) -> Any:
        if project in (_PROJECT_UNBOUNDED, _PROJECT_SHALLOW, _PROJECT_LEAF):
            return project
        policy = project["_meta"]
        if policy.name is not None:
            return ("named", policy.name)
        entries: list[tuple[str, Any]] = [
            ("_meta", policy),
            (
                "relations",
                tuple(
                    sorted(
                        (relation_name, self._project_signature(nested_project))
                        for relation_name, nested_project in project[
                            "relations"
                        ].items()
                    )
                ),
            ),
        ]
        insert_only = policy.insert_only_signature()
        if insert_only is not None:
            entries.append(("insert_only", insert_only))
        if policy.inputs:
            entries.append(("inputs", policy.inputs))
        return tuple(entries)

    def _project_suffix(self, project: Any) -> str:
        signature = self._project_signature(project)
        return self._signature_suffix(signature)

    def _signature_suffix(self, signature: Any) -> str:
        if signature == _PROJECT_UNBOUNDED:
            return ""
        digest = hashlib.sha1(repr(signature).encode("utf-8")).hexdigest()[:8]
        return f"_{digest}"

    def _project_name(self, project: Any) -> str | None:
        if project in (_PROJECT_UNBOUNDED, _PROJECT_SHALLOW, _PROJECT_LEAF):
            return None
        return project["_meta"].name

    def _type_name(
        self,
        model: type,
        project: Any,
        kind: str,
        default: str,
        *,
        filled_by: str | None = None,
    ) -> str:
        name = self._project_name(project)
        under = self._filled_suffix(filled_by)
        if name is None:
            return (
                f"{default}{model.__name__}NodeInput{under}"
                f"{self._project_suffix(project)}"
            )
        return f"{name}{kind}{under}"

    def _relation_type_name(
        self,
        owner_model: type,
        owner_project: Any,
        spec: RelationSpec,
        child_project: Any,
        *,
        kind: str,
        default: str,
    ) -> str:
        owner_name = self._project_name(owner_project)
        if owner_name is None:
            return (
                f"{owner_model.__name__}{spec.name.title()}{default}"
                f"{self._project_suffix(child_project)}"
            )
        relation = "".join(part[:1].upper() + part[1:] for part in spec.name.split("_"))
        return f"{owner_name}{relation}{kind}"

    def _child_project(self, project: Any, relation_name: str) -> Any:
        if project == _PROJECT_UNBOUNDED:
            return _PROJECT_UNBOUNDED
        if project == _PROJECT_SHALLOW:
            return _PROJECT_LEAF
        if project == _PROJECT_LEAF:
            return _PROJECT_LEAF
        return project["relations"][relation_name]

    def _root_input_type(
        self,
        operation: str,
        models: tuple[type, ...],
        root_projects: dict[str, Any],
        *,
        name: str | None = None,
    ) -> type:
        cache = (
            self._root_create_inputs
            if operation == "create"
            else self._root_update_inputs
        )
        root_signature = tuple(
            (model.__name__, self._project_signature(root_projects[_model_key(model)]))
            for model in models
        )
        cache_key = (root_signature, name)
        if cache_key in cache:
            return cache[cache_key]

        annotations: dict[str, Any] = {}
        defaults: dict[str, Any] = {}
        for model in models:
            key = _model_key(model)
            if not self._policy_from_project(root_projects[key]).offers(operation):
                raise ValueError(
                    f"{operation}_node_input() cannot include {model.__name__}: its "
                    f"projection has no {operation} operation"
                )
            annotations[key] = (
                self._create_input(model, root_projects[key])
                if operation == "create"
                else self._update_input(model, root_projects[key])
            ) | None
            defaults[key] = strawberry.UNSET

        root_suffix = self._signature_suffix(root_signature)
        class_name = name or (
            f"{'Create' if operation == 'create' else 'Update'}NodeInput{root_suffix}"
        )
        cls = type(
            class_name,
            (),
            {"__annotations__": annotations, **defaults},
        )
        result = strawberry.input(cls, one_of=True)
        result.__mutation_models__ = {  # type: ignore[attr-defined]
            _model_key(model): model for model in models
        }
        cache[cache_key] = result
        return result

    def _create_input(
        self, model: type, project: Any, *, filled_by: str | None = None
    ) -> type:
        """The create input for *model*.

        *filled_by* names the link a parent sets on a row created under it. When
        that link would be required, the row gets a type of its own without it.
        """
        if not self._differs_under_parent(model, project, filled_by):
            filled_by = None
        signature = self._project_signature(project)
        cache_key = (model, signature, filled_by)
        if cache_key in self._create_inputs:
            return self._create_inputs[cache_key]

        op_fields = self._op_fields_for(project, "create", model)
        cls = type(
            self._type_name(model, project, "Create", "Create", filled_by=filled_by),
            (),
            {},
        )
        self._create_inputs[cache_key] = cls
        self._populate_model_input(
            cls,
            model,
            operation="create",
            project=project,
            op_fields=op_fields,
            include_id=False,
            filled_by=filled_by,
        )
        result = strawberry.input(cls)
        result.__orm_model__ = model  # type: ignore[attr-defined]
        self._create_inputs[cache_key] = result
        return result

    def _update_input(
        self, model: type, project: Any, *, include_id: bool = True
    ) -> type:
        signature = self._project_signature(project)
        cache_key = (model, signature, include_id)
        if cache_key in self._update_inputs:
            return self._update_inputs[cache_key]

        op_fields = self._op_fields_for(project, "update", model)
        cls = type(
            self._type_name(
                model,
                project,
                "Update" if include_id else "Patch",
                "Update" if include_id else "UpdatePatch",
            ),
            (),
            {},
        )
        self._update_inputs[cache_key] = cls
        self._populate_model_input(
            cls,
            model,
            operation="update",
            project=project,
            op_fields=op_fields,
            include_id=include_id,
        )
        result = strawberry.input(cls)
        result.__orm_model__ = model  # type: ignore[attr-defined]
        self._update_inputs[cache_key] = result
        return result

    def _where_input(self, model: type, project: Any) -> type:
        policy = self._policy_from_project(project)
        if policy.upsert_where is None:
            raise ValueError(f"Model {model.__name__} project has no upsert.where")
        signature = self._project_signature(project)
        cache_key = (model, signature)
        if cache_key in self._where_inputs:
            return self._where_inputs[cache_key]

        annotations: dict[str, Any] = {}
        defaults: dict[str, Any] = {}
        type_by_name = {
            field_name: field_type
            for field_name, field_type, is_relation, _related in self._backend._introspect_model(
                model
            )
            if not is_relation
        }
        for field_name in policy.upsert_where:
            field_type = (
                strawberry.ID if field_name == "id" else type_by_name[field_name]
            )
            if policy.upsert_where_optional:
                annotations[field_name] = field_type | None
                defaults[field_name] = strawberry.UNSET
            else:
                annotations[field_name] = field_type

        cls = type(
            self._type_name(model, project, "Where", "Where"),
            (),
            {"__annotations__": annotations, **defaults},
        )
        result = strawberry.input(cls)
        result.__orm_model__ = model  # type: ignore[attr-defined]
        self._where_inputs[cache_key] = result
        self._backend._input_registry.setdefault(model, []).append(
            (cls.__name__, set(annotations) - {"id"}, "match")
        )
        return result

    def _required_links(self, model: type) -> set[str]:
        """The single links of *model* a new row needs: its key is required."""
        required = self._backend._required_columns(model)
        return {
            name
            for name, spec in self._relation_specs(model).items()
            if spec.relation_mode == "forward_fk" and spec.fk_column in required
        }

    def _differs_under_parent(
        self, model: type, project: Any, filled_by: str | None
    ) -> bool:
        """Whether a row created under a parent setting *filled_by* needs a
        create input of its own: the one at the root would require that link."""
        if filled_by is None or filled_by not in self._required_links(model):
            return False
        if project == _PROJECT_LEAF:
            return False
        named = set(project["relations"]) if isinstance(project, dict) else None
        if named is not None and filled_by not in named:
            return False
        # Left out of every input of the model, as the inputs leave it out.
        spec = self._relation_specs(model)[filled_by]
        unwritable = self._hidden_fields(model) | self._backend._generic_key_columns(
            model
        )
        return not (
            self._written_by(spec) & unwritable
            or self._backend._exclude_generated_sensitive_field(filled_by, named)
        )

    @staticmethod
    def _filled_by(spec: RelationSpec) -> str | None:
        """The link a row created through *spec* is given by its parent."""
        return spec.back_link if spec.relation_mode == "reverse_fk" else None

    @staticmethod
    def _filled_suffix(filled_by: str | None) -> str:
        if filled_by is None:
            return ""
        return "Under" + "".join(
            part[:1].upper() + part[1:] for part in filled_by.split("_")
        )

    def _upsert_input(
        self,
        model: type,
        project: Any,
        *,
        name: str | None = None,
        filled_by: str | None = None,
    ) -> type:
        policy = self._policy_from_project(project)
        # Its ``create`` is the one that differs under a parent.
        if not policy.offers("create") or not self._differs_under_parent(
            model, project, filled_by
        ):
            filled_by = None
        signature = self._project_signature(project)
        cache_key = (model, signature, name, filled_by)
        if cache_key in self._upsert_inputs:
            return self._upsert_inputs[cache_key]

        on_match = policy.effective_on_match
        cls = type(
            name
            or self._type_name(model, project, "Upsert", "Upsert", filled_by=filled_by),
            (),
            {},
        )
        self._upsert_inputs[cache_key] = cls
        cls.__annotations__ = {"where": self._where_input(model, project)}
        behaviour = _MATCH_BEHAVIOUR[on_match]
        if policy.match_rules_configured:
            cls.where = strawberry.field(
                description=f"Fields that find an existing {model.__name__}. "
                f"{behaviour}"
            )
        if policy.offers("create"):
            cls.__annotations__["create"] = (
                self._create_input(model, project, filled_by=filled_by) | None
            )
            cls.create = (
                strawberry.field(
                    default=strawberry.UNSET,
                    description=f"Creates the {model.__name__} when nothing "
                    f"matches `where`. {behaviour}",
                )
                if policy.match_rules_configured
                else strawberry.UNSET
            )
        if on_match == "UPDATE":
            cls.__annotations__["update"] = (
                self._update_input(model, project, include_id=False) | None
            )
            cls.update = strawberry.UNSET
        result = strawberry.input(cls)
        result.__orm_model__ = model  # type: ignore[attr-defined]
        result.__upsert_policy__ = {  # type: ignore[attr-defined]
            "where_fields": policy.upsert_where,
            "on_match": on_match,
            "on_match_links": policy.effective_on_match_links,
            "immutable": policy.immutable,
            "max_visits": policy.max_visits,
        }
        self._upsert_inputs[cache_key] = result
        return result

    def _upsert_field_description(self, model: type, project: Any) -> str | None:
        policy = self._policy_from_project(project)
        if not policy.match_rules_configured:
            return None
        return (
            f"Finds the {model.__name__} by `where`, or creates it from `create`. "
            f"{_MATCH_BEHAVIOUR[policy.effective_on_match]}"
        )

    def _populate_model_input(
        self,
        cls: type,
        model: type,
        *,
        operation: str,
        project: Any,
        op_fields: OpFields,
        include_id: bool,
        filled_by: str | None = None,
    ) -> None:
        annotations: dict[str, Any] = {}
        defaults: dict[str, Any] = {}
        relation_specs = self._relation_specs(model)
        generic_keys = self._backend._generic_key_columns(model)
        excluded_scalar_fields = {
            spec.fk_column
            for spec in relation_specs.values()
            if spec.fk_column is not None and spec.relation_mode == "forward_fk"
        } | generic_keys
        row_keys = self._backend._row_keys(model)
        allowed_scalars = None if op_fields.fields is None else set(op_fields.fields)
        hidden = self._hidden_fields(model)
        required: set[str] = set()
        if operation == "create":
            # An upsert that matches nothing seeds the new row from ``where``,
            # so a column sent there need not be sent in ``create`` again. A
            # ``where`` whose fields are optional may leave it out, so then
            # ``create`` still asks for it.
            policy = self._policy_from_project(project)
            seeded = () if policy.upsert_where_optional else (policy.upsert_where or ())
            required = self._backend._required_columns(model) - set(seeded)
        # A link whose key is required is required too. The one a parent sets
        # on a row created under it is left out below.
        required_links = (
            self._required_links(model) - {filled_by}
            if operation == "create"
            else set()
        )

        for (
            field_name,
            field_type,
            is_relation,
            related_model,
        ) in self._backend._introspect_model(model):
            if is_relation:
                continue
            if field_name in excluded_scalar_fields or field_name in hidden:
                continue
            # A key into another model is written through its relation, where
            # the related repo's scope_query and can_link apply.
            if self._backend._is_forward_fk_attname_field(is_relation, related_model):
                continue
            if self._backend._exclude_generated_sensitive_field(
                field_name, op_fields.fields
            ):
                continue
            if field_name in row_keys:
                continue
            if allowed_scalars is not None and field_name not in allowed_scalars:
                continue
            if field_name in required:
                annotations[field_name] = field_type
                continue
            annotations[field_name] = field_type | None
            defaults[field_name] = strawberry.UNSET

        if include_id:
            annotations["id"] = strawberry.ID

        relations: dict[str, RelationSpec] = {}
        if project != _PROJECT_LEAF:
            named = set(project["relations"]) if isinstance(project, dict) else None
            for field_name, spec in relation_specs.items():
                if named is not None and field_name not in named:
                    continue
                # Its parent sets it, and refuses it sent.
                if field_name == filled_by:
                    continue
                leaked = self._written_by(spec) & hidden
                if leaked and named is not None:
                    raise ValueError(
                        f"The project for {model.__name__} names the relation "
                        f"'{field_name}', but the GraphQL type for "
                        f"{model.__name__} excludes {sorted(leaked)}. Hiding a "
                        f"relation, or the foreign key column it sets, from "
                        f"reads leaves it writable unless the input leaves the "
                        f"relation out too; remove '{field_name}' from the project."
                    )
                generic = self._written_by(spec) & generic_keys
                if generic and named is not None:
                    raise ValueError(
                        f"The project for {model.__name__} names the relation "
                        f"'{field_name}', which sets {sorted(generic)}, the "
                        f"content type of a generic foreign key. Re-pointed, it "
                        f"would read the key as a row of another model, which no "
                        f"repo is asked about; remove '{field_name}' from the project."
                    )
                if (
                    leaked
                    or generic
                    or self._backend._exclude_generated_sensitive_field(
                        field_name, named
                    )
                ):
                    continue
                relations[field_name] = spec
                child_project = self._child_project(project, field_name)
                if spec.kind == "single":
                    link = self._single_relation_input(
                        model, spec, child_project, owner_project=project
                    )
                    if field_name in required_links:
                        annotations[field_name] = link
                    else:
                        annotations[field_name] = link | None
                        defaults[field_name] = strawberry.UNSET
                else:
                    ref = self._list_relation_ref_type(
                        model, spec, child_project, owner_project=project
                    )
                    annotations[field_name] = list[ref] | None
                    defaults[field_name] = strawberry.UNSET

        inputs = (
            self._policy_from_project(project).inputs if operation == "create" else ()
        )
        for field_name, annotation in inputs:
            annotations[field_name] = annotation
            if _takes_null(annotation):
                defaults[field_name] = strawberry.UNSET

        cls.__annotations__ = annotations
        for name, default in defaults.items():
            setattr(cls, name, default)
        cls.__orm_relations__ = relations  # type: ignore[attr-defined]
        cls.__orm_inputs__ = tuple(name for name, _ in inputs)  # type: ignore[attr-defined]
        self._register_input(model, cls, annotations)

    def _single_relation_input(
        self,
        owner_model: type,
        spec: RelationSpec,
        child_project: Any,
        *,
        owner_project: Any = _PROJECT_UNBOUNDED,
    ) -> type:
        cache_key = (
            owner_model,
            self._project_name(owner_project),
            spec.name,
            self._project_signature(child_project),
        )
        if cache_key in self._single_ops:
            return self._single_ops[cache_key]

        cls = type(
            self._relation_type_name(
                owner_model,
                owner_project,
                spec,
                child_project,
                kind="Link",
                default="NodeRelationInput",
            ),
            (),
            {},
        )
        self._single_ops[cache_key] = cls
        policy = self._policy_from_project(child_project)
        enabled = self._enabled_ops(policy, kind="single")
        if not enabled:
            raise ValueError(
                f"Singular relation '{spec.name}' on {owner_model.__name__} "
                f"requires at least one of create, update, upsert"
            )

        filled_by = self._filled_by(spec)
        annotations: dict[str, Any] = {}
        if "create" in enabled:
            annotations["create"] = (
                self._create_input(
                    spec.related_model, child_project, filled_by=filled_by
                )
                | None
            )
            cls.create = strawberry.UNSET
        if "update" in enabled:
            annotations["update"] = (
                self._update_input(spec.related_model, child_project) | None
            )
            cls.update = strawberry.UNSET
        if "upsert" in enabled:
            annotations["upsert"] = (
                self._upsert_input(
                    spec.related_model, child_project, filled_by=filled_by
                )
                | None
            )
            description = self._upsert_field_description(
                spec.related_model, child_project
            )
            cls.upsert = (
                strawberry.field(default=strawberry.UNSET, description=description)
                if description is not None
                else strawberry.UNSET
            )

        cls.__annotations__ = annotations

        can_repoint = (
            "create" in enabled or "upsert" in enabled
        ) and not policy.immutable
        on_replace_options: tuple[str, ...] = ("DISCONNECT",)
        if can_repoint and policy.on_replace_options is not None:
            on_replace_options = policy.on_replace_options
        has_on_replace = len(on_replace_options) > 1
        if has_on_replace:
            cls.__annotations__["on_replace"] = RelationRemovalPolicy | None
            cls.on_replace = strawberry.field(
                default=strawberry.UNSET,
                name="onReplace",
            )
        cls.__relation_policy__ = {  # type: ignore[attr-defined]
            "on_replace_options": on_replace_options,
            "default_on_replace": self._default_option(
                on_replace_options, "DISCONNECT"
            ),
            **self._relation_policy_metadata(policy, enabled),
        }
        cls.__child_project__ = child_project  # type: ignore[attr-defined]
        cls.__orm_model__ = spec.related_model  # type: ignore[attr-defined]

        # ``onReplace`` rides alongside the chosen operation, which a @oneOf
        # input cannot express; the runtime enforces one operation instead.
        result = strawberry.input(cls, one_of=not has_on_replace)
        self._single_ops[cache_key] = result
        return result

    def _relation_policy_metadata(
        self, policy: RelationPolicy, enabled: set[str]
    ) -> dict[str, Any]:
        return {
            "allowed_ops": frozenset(enabled),
            "on_match": policy.effective_on_match,
            "immutable": policy.immutable,
            "max_visits": policy.max_visits,
        }

    def _list_relation_ref_type(
        self,
        owner_model: type,
        spec: RelationSpec,
        child_project: Any,
        *,
        owner_project: Any = _PROJECT_UNBOUNDED,
    ) -> type:
        cache_key = (
            owner_model,
            self._project_name(owner_project),
            spec.name,
            self._project_signature(child_project),
        )
        if cache_key in self._list_ops:
            return self._list_ops[cache_key]

        policy = self._policy_from_project(child_project)
        enabled = self._enabled_ops(policy, kind="many")
        if not enabled:
            raise ValueError(
                f"List relation '{spec.name}' on {owner_model.__name__} "
                f"requires at least one operation"
            )

        filled_by = self._filled_by(spec)
        create_type = (
            self._create_input(spec.related_model, child_project, filled_by=filled_by)
            if "create" in enabled
            else None
        )
        if "update" in enabled:
            update_type: type | None | Literal[False] = self._update_input(
                spec.related_model, child_project
            )
        else:
            update_type = False
        upsert_type = (
            self._upsert_input(spec.related_model, child_project, filled_by=filled_by)
            if "upsert" in enabled
            else None
        )
        upsert_description = (
            self._upsert_field_description(spec.related_model, child_project)
            if upsert_type is not None
            else None
        )

        ref_type = make_ref_type(
            spec.related_model,
            create=create_type,
            update=update_type,
            upsert=upsert_type,
            unlink="unlink" in enabled,
            delete="delete" in enabled,
            name=self._relation_type_name(
                owner_model,
                owner_project,
                spec,
                child_project,
                kind="Item",
                default="Ref",
            ),
            descriptions=(
                {"upsert": upsert_description}
                if upsert_description is not None
                else None
            ),
        )
        ref_type.__child_project__ = child_project  # type: ignore[attr-defined]
        ref_type.__orm_model__ = spec.related_model  # type: ignore[attr-defined]
        ref_type.__relation_policy__ = self._relation_policy_metadata(  # type: ignore[attr-defined]
            policy, enabled
        )
        self._list_ops[cache_key] = ref_type
        return ref_type

    def _relation_specs(self, model: type) -> dict[str, RelationSpec]:
        if model in self._relation_cache:
            return self._relation_cache[model]

        backend_name = self._backend.__class__.__name__
        if backend_name == "DjangoBackend":
            build = _django_relation_specs
        elif backend_name == "SQLAlchemyBackend":
            build = _sqlalchemy_relation_specs
        elif backend_name == "TortoiseBackend":
            build = _tortoise_relation_specs
        else:
            raise ValueError(f"Unsupported backend for node mutations: {backend_name}")
        specs = build(model, self._backend._row_keys)

        # Linked or created through one of these, a row's key would be written:
        # this row's, or that of the one row a reverse link holds.
        row_keys = self._backend._row_keys(model)
        specs = {
            name: spec
            for name, spec in specs.items()
            if name not in row_keys and not (spec.kind == "single" and spec.link_is_key)
        }
        self._relation_cache[model] = specs
        return specs


def _django_relation_specs(
    model: type, row_keys_of: Callable[[type], set[str]]
) -> dict[str, RelationSpec]:
    from django.db import models

    specs: dict[str, RelationSpec] = {}
    for field in model._meta.get_fields():  # type: ignore[attr-defined]
        if isinstance(field, (models.ManyToManyField, models.ManyToManyRel)):
            specs[field.name] = RelationSpec(
                name=field.name,
                related_model=field.related_model,
                kind="many",
                relation_mode="many_to_many",
                nullable=True,
            )
        elif isinstance(field, models.ManyToOneRel) and not field.one_to_one:
            remote_field = field.field.name
            specs[field.name] = RelationSpec(
                name=field.name,
                related_model=field.related_model,
                kind="many",
                relation_mode="reverse_fk",
                remote_attr=remote_field,
                nullable=getattr(field.field, "null", False),
                link_is_key=remote_field in row_keys_of(field.related_model),
                back_link=remote_field,
            )
        elif isinstance(field, models.ForeignKey):
            specs[field.name] = RelationSpec(
                name=field.name,
                related_model=field.related_model,
                kind="single",
                relation_mode="forward_fk",
                fk_column=getattr(field, "attname", None),
                nullable=getattr(field, "null", False),
            )
    return specs


def _sqlalchemy_relation_specs(
    model: type, row_keys_of: Callable[[type], set[str]]
) -> dict[str, RelationSpec]:
    from sqlalchemy import inspect as sa_inspect

    mapper = sa_inspect(model)
    specs: dict[str, RelationSpec] = {}
    for rel in mapper.relationships:
        # Unlinking clears only the related row's keys; ``remote_side`` also
        # holds columns a primaryjoin filters on, such as ``Task.done``.
        keys_nullable = all(remote.nullable for _, remote in rel.local_remote_pairs)
        related_keys = row_keys_of(rel.mapper.class_)
        link_is_key = any(
            prop.key in related_keys
            for prop in rel.mapper.column_attrs
            if set(prop.columns).intersection(
                remote for _, remote in rel.local_remote_pairs
            )
        )
        deletes_orphans = bool(rel.cascade.delete_orphan)
        # ``back_populates`` names it only when both sides do; a ``backref``
        # is known by the reverse property alone.
        back_link = next(
            (
                prop.key
                for prop in rel._reverse_property
                if prop.direction.name == "MANYTOONE"
            ),
            rel.back_populates,
        )
        if rel.secondary is not None:
            specs[rel.key] = RelationSpec(
                name=rel.key,
                related_model=rel.mapper.class_,
                kind="many",
                relation_mode="many_to_many",
                nullable=True,
                deletes_orphans=deletes_orphans,
            )
        elif rel.uselist:
            specs[rel.key] = RelationSpec(
                name=rel.key,
                related_model=rel.mapper.class_,
                kind="many",
                relation_mode="reverse_fk",
                remote_attr=rel.back_populates,
                nullable=keys_nullable,
                deletes_orphans=deletes_orphans,
                link_is_key=link_is_key,
                back_link=back_link,
            )
        elif rel.direction.name == "ONETOMANY":
            # A one-to-one held by the related row's foreign key.
            specs[rel.key] = RelationSpec(
                name=rel.key,
                related_model=rel.mapper.class_,
                kind="single",
                relation_mode="reverse_fk",
                remote_attr=rel.back_populates,
                nullable=keys_nullable,
                deletes_orphans=deletes_orphans,
                link_is_key=link_is_key,
                back_link=back_link,
            )
        else:
            # The attribute, which ``exclude=`` names, not the database column.
            fk_column = (
                rel.parent.get_property_by_column(rel.local_remote_pairs[0][0]).key
                if rel.local_columns
                else None
            )
            back = next(
                (prop for prop in rel._reverse_property if not prop.uselist), None
            )
            specs[rel.key] = RelationSpec(
                name=rel.key,
                related_model=rel.mapper.class_,
                kind="single",
                relation_mode="forward_fk",
                fk_column=fk_column,
                nullable=all(column.nullable for column in rel.local_columns)
                if rel.local_columns
                else True,
                deletes_orphans=deletes_orphans,
                taken_from=None if back is None else back.key,
                orphans_holder=back is not None and bool(back.cascade.delete_orphan),
            )
    return specs


def _tortoise_relation_specs(
    model: type, row_keys_of: Callable[[type], set[str]]
) -> dict[str, RelationSpec]:
    from strawberry_orm.backends.tortoise import (
        _FORWARD_REL_TYPES,
        _relation_kind,
        _resolve_related_model,
    )

    specs: dict[str, RelationSpec] = {}
    for field_name, field in model._meta.fields_map.items():  # type: ignore[attr-defined]
        field_type = _relation_kind(field)
        if field_type is None:
            continue
        # Before Tortoise.init a relation only names its model.
        related_model = _resolve_related_model(model, field)
        if field_type in _FORWARD_REL_TYPES:
            if related_model is None:
                raise ValueError(
                    f"{model.__name__}.{field_name} names {field.model_name!r}, "
                    f"which is not in {model.__module__} and is not known until "
                    f"Tortoise.init() has run. Build the node inputs for "
                    f"{model.__name__} after Tortoise.init(), or import that "
                    f"model into {model.__module__}."
                )
            specs[field_name] = RelationSpec(
                name=field_name,
                related_model=related_model,
                kind="single",
                relation_mode="forward_fk",
                fk_column=f"{field_name}_id",
                nullable=getattr(field, "null", False),
            )
        elif field_type == "ManyToManyFieldInstance" and related_model is not None:
            specs[field_name] = RelationSpec(
                name=field_name,
                related_model=related_model,
                kind="many",
                relation_mode="many_to_many",
                nullable=True,
            )
        elif field_type == "BackwardFKRelation":
            relation_field = getattr(field, "relation_field", "")
            remote_attr = (
                relation_field[:-3]
                if relation_field.endswith("_id")
                else relation_field
            )
            remote_fields = related_model._meta.fields_map  # type: ignore[attr-defined]
            specs[field_name] = RelationSpec(
                name=field_name,
                related_model=related_model,
                kind="many",
                relation_mode="reverse_fk",
                remote_attr=remote_attr,
                nullable=getattr(remote_fields.get(relation_field), "null", False),
                link_is_key=remote_attr in row_keys_of(related_model),
                back_link=remote_attr,
            )
    return specs
