# strawberry-orm

[Tests](https://github.com/strawberry-graphql/strawberry-orm/actions/workflows/tests.yml)
[codecov](https://codecov.io/gh/strawberry-graphql/strawberry-orm)

Backend-agnostic schema generation for [Strawberry GraphQL](https://strawberry.rocks/) on Django ORM, SQLAlchemy, and Tortoise ORM.

> **Warning** — `strawberry-orm` is still in **alpha**. Expect breaking changes and incomplete APIs while the package stabilizes.

This file says which call to use. [Behavior](docs/behavior.md) is the detail behind a rule: how a load is planned, what a write does to a subclass row, and the limits on filters, pages, groups, and MCP tools. Signatures are in the [API reference](API_REFERENCE.md).

## Start here

| Task | Call | Section |
| --- | --- | --- |
| Expose a model | `@orm.type`, `auto` | [Defining types](#defining-types) |
| Hide rows on every read | `scope_rows` | [scope_rows](#scope_rows--one-model-one-type) |
| Hide rows on every write | `AbstractRepo.scope_query` | [Writes](#writes-do-not-apply-scope_rows) |
| One scope for reads and writes | `@orm.type(PostRepo)` | [One scope](#one-scope-for-reads-and-writes-ormtypepostrepo) |
| A field the optimizer can see | `orm.field.eager` | [Fields](#the-two-kinds-of-field) |
| A field that needs the parent row | `orm.field.lazy` | [Fields](#the-two-kinds-of-field) |
| A value derived from the row | `@orm.field.computed` | [Fields](#the-two-kinds-of-field) |
| Page a list | `orm.connection.eager` / `.lazy` | [Connection fields](#connection-fields) |
| Filter or order | `orm.filter`, `orm.order` | [Filters and ordering](#filters-and-ordering) |
| Create, update, or match through the library | `upsert_node_input`, `apply_upsert` | [Mutations](#mutations) |
| Create inputs that are no column | `_meta.inputs`, `on_inputs` | [Inputs](#inputs-that-are-no-column-_metainputs) |
| Several APIs from one set of types | `orm.schema(tags=...)` | [tags](#several-schemas-from-one-set-of-types-tags) |
| Typed `data` / `errors` | `orm.payload` | [Payloads](#data--errors-payloads) |
| Serve operations to an MCP client | `mcp_server` | [MCP](#mcp-your-operations-as-tools) |

### Rules that fail silently

These run. They also return rows, or accept writes, that the type was meant to hide.

1. `scope_rows` narrows reads. `apply_upsert` and `apply_ref_list` find rows through the model's repo. A writable model needs an `AbstractRepo` whose `scope_query` narrows the query the way `scope_rows` does. Without one, a client can update, link, or re-point any row by its id, and an upsert's `where` reports whether a hidden row holds those values. Build the type from the repo, `@orm.type(PostRepo)`, and one `scope_query` serves both. [Writes do not apply `scope_rows`](#writes-do-not-apply-scope_rows).
2. A parent's `scope_rows` chooses which parents come back. It does not filter the children, even when it joins the child table. Scope every type a client can reach. [Parent scoping](#parent-scoping-does-not-flow-to-children).
3. A resolver that returns a `list`, `.first()`, or `.all()` has already run the query, so `scope_rows` is never applied to it. Return the query. Relations under rows you returned are still scoped when they load.
4. `on=` is required when the GraphQL name differs from the relation. `published_posts` is not taken to mean `posts`.
5. A connection on a plain `@strawberry.type` queries the whole table, including when the field is nested. Put a connection over a relation on an `@orm.type`.
6. `orm.input(..., include=["author_id"])` writes that foreign key as a plain value. The related repo's `scope_query` and `can_link` are not asked. Set the relation in the resolver after checking the row, or write it through a [node input](#node-mutation-inputs).
7. A generated `where` is built from the model. A column the type never shows can still be matched on, and match or no match reveals its value. List the fields `_meta.upsert.where` may use, or `exclude=` the column on the type. [Write inputs follow the model](#write-inputs-follow-the-model).
8. Build with `orm.schema()`. A plain `strawberry.Schema` applies no `scope_rows`, and serving a row of an `@orm.type` is refused.

## Installation

```bash
uv add "strawberry-orm[sqlalchemy]"   # or [django] or [tortoise]
```

```bash
pip install "strawberry-orm[sqlalchemy]"
```

Requires Python `>=3.12` and `strawberry-graphql>=0.311.0`.

## Quick start

Users and their published posts. `PostType.scope_rows` runs wherever a Post row loads, including under `users`. The models are `User` and `Post`, and `Post.is_published` is a boolean.

```python
import strawberry
from strawberry_orm import StrawberryORM, auto

orm = StrawberryORM.for_sqlalchemy(
    dialect="postgresql",
    session_getter=lambda info: info.context["session"],
)

@orm.type(Post)
class PostType:
    id: auto
    title: auto

    @classmethod
    def scope_rows(cls, select, info):
        return select.where(Post.is_published.is_(True))

@orm.type(User)
class UserType:
    id: auto
    name: auto
    posts: list[PostType]

@strawberry.type
class Query:
    users: list[UserType] = orm.field.eager()

schema = orm.schema(query=Query)
# schema.execute_sync("{ users { name posts { title } } }", context_value={"session": session})
```

The same schema on Django or Tortoise differs only in the constructor and in the query object `scope_rows` receives. [Choose a backend](#choose-a-backend).

## Choose a backend

The schema each backend generates is the same. The session is what differs.

| Backend | Constructor | Session |
| --- | --- | --- |
| Django | `StrawberryORM.for_django(...)` | Implicit. A custom async resolver that touches the ORM still needs `sync_to_async`. |
| SQLAlchemy | `StrawberryORM.for_sqlalchemy(dialect=..., session_getter=...)` | Per request, from `session_getter`, `info.context["session"]`, `info.context.session`, or `info.context.get_session()`. Sync or async. |
| Tortoise | `StrawberryORM.for_tortoise(...)` | Implicit and async-only. `await` in resolvers. [Async](#async-usage). |

Every constructor takes the same options. The ones an app sets are under [Backend options](#backend-options). The full table is in the [API reference](API_REFERENCE.md#options).

### Reading the examples

Your own `scope_rows`, `scope=`, and resolvers are the one place the backends differ: the query object you are handed.

| | Django | Tortoise | SQLAlchemy |
| --- | --- | --- | --- |
| You receive | `QuerySet` | `QuerySet` | `Select` |
| Parameter name | `queryset` | `queryset` | `select` |
| Narrow | `queryset.filter(is_published=True)` | `queryset.filter(is_published=True)` | `select.where(Post.is_published.is_(True))` |
| Exclude | `queryset.exclude(title="x")` | `queryset.exclude(title="x")` | `select.where(Post.title != "x")` |
| Order | `queryset.order_by("name")` | `queryset.order_by("name")` | `select.order_by(Tag.name)` |
| One parent's rows | `Post.objects.filter(author=self)` | `Post.filter(author_id=self.id)` | `select(Post).where(Post.author_id == self.id)` |
| Every row of a model | `orm.get_default_queryset(Post)` | `orm.get_default_queryset(Post)` | `orm.get_default_queryset(Post)` |

Examples below are SQLAlchemy. Copy the row for your backend. `orm.get_default_queryset(Model)` is the same on all three.

## Defining types

A relation field loads the related model, and that model's type scopes the rows. [How a load is planned](docs/behavior.md#how-loading-works).

### `@orm.type(Model)`

```python
from strawberry_orm import auto

@orm.type(User, exclude=["password_hash", "api_key"], name="PublicUser")
class PublicUserType:
    id: auto
    name: auto
    email: auto
```

`auto` is `strawberry.auto`. The backend resolves each field's Python type from the model.

`include=` and `exclude=` choose columns. `include=` has to name every field the class declares or inherits, other than one with a resolver of its own; leaving one out raises `ValueError`. Output types do not hide sensitive columns on their own: `exclude=` the ones this type must not show. `filters=`, `order=`, `group=`, and `aggregate=` attach generated argument types to fields of this type.

```python
@orm.type(Post)
class PostType:
    id: auto
    title: auto
    tags: list[TagType]
    author: AuthorType | None
```

`list[PostType] | None` and `Optional[list[PostType]]` are to-many relations, and they take `filter` and `order`. A bare default on a relation (`author: AuthorType | None = None`) is refused: the library resolves the relation, so the default would never be read.

### `scope_rows` — one model, one type

`scope_rows` is handed the query about to run and returns a narrower one. Define it on the type of the model being loaded. One query runs one hook per model:

| Query | Root | Nested |
| --- | --- | --- |
| `posts { … }` | `PostType.scope_rows` | — |
| `users { posts { … } }` | `UserType.scope_rows` | `PostType.scope_rows` |
| `posts { author { … } }` | `PostType.scope_rows` | `UserType.scope_rows` |

It is called positionally. Name the parameter for what arrives: `queryset` on Django and Tortoise, `select` on SQLAlchemy, `query` in code that serves either.

A scope narrows with conditions. A limit, offset, or fetch (`.limit(2)`, `qs[:2]`, `.offset(1)`) is refused, because the same scope runs inside counts, groups, and filters. `.limit(0)`, `[:0]`, and `.none()` hide every row. Read the caller from `info.context`; a tenant id written into the method is the same tenant for every request.

A row of a subclass is a row of the model too, and the model's `scope_rows` applies. Where a subclass type adds its own, both apply, except a subclass that keeps its rows in a table of its own. [Subclass scopes](docs/behavior.md#scope_rows--one-model-one-type).

### One scope for reads and writes: `@orm.type(PostRepo)`

Build the type from the model's repo, and the repo's `scope_query` is the type's `scope_rows` as well. The rows a client reads are then the rows a write can find, with no second method to keep in step.

```python
class PostRepo(AbstractRepo[Post]):
    def scope_query(self, query, info):
        return query.where(Post.tenant_id == info.context["tenant_id"])

@orm.type(PostRepo)                     # the model comes from the repo
class PostType:
    id: auto
    title: auto

@orm.type(Post, repo=TenantRepo)        # a repo bound to no model
class PostCard:
    id: auto
```

The repo is registered for the model's writes, as `repos={Post: PostRepo}` would register it. Several types can be built from one repo. These are refused when the type is built:

- `repos=` gives the model a different repo, or the ORM was created with `policy=`.
- The class defines or inherits `scope_rows`, or another type over the model has a scope of its own.
- `scope_query` is `async def`. Reads and writes both call it as a plain function, and it only adds conditions.

A repo that keeps the default `scope_query` adds no scope, and the missing-scope warning names the repo. Read through a subclass's type, a row is held to the subclass repo's scope and the base's, as a write is. Read through the base's type, a subclass row that comes back as a base row is held to the base's scope alone, while a write through the base still asks the subclass's repo, so it changes no more than the read shows. [Subclass scopes](docs/behavior.md#writes-do-not-apply-scope_rows).

### Parent scoping does not flow to children

`users { posts { … } }` loads users, then posts. A filter on the parent chooses which users come back. It does not filter the posts, even when the filter joins `posts`.

```python
@orm.type(User)
class UserType:
    posts: list[PostType]

    @classmethod
    def scope_rows(cls, select, info):
        # "has a published post": Bob, who has only a draft, is left out.
        # Alice's draft still loads, because PostType has no scope of its own.
        return select.join(User.posts).where(Post.is_published.is_(True)).distinct()
```

| Goal | Where |
| --- | --- |
| Hide users with no published posts | `UserType.scope_rows`, joining `posts` |
| Hide drafts under every user | `PostType.scope_rows` |
| Hide drafts on one relation only | `scope=` on that field |
| Both | Both hooks. They are independent. |

### `orm.input(Model)` and `orm.partial(Model)`

```python
CreateUserInput = orm.input(User, include=["name", "email"])
UpdateUserInput = orm.partial(User, include=["name", "email"])
```

`orm.input` is for creating a row: it requires every column the row cannot be written without. `orm.partial` is for changing one: every field may be left out, and is then `strawberry.UNSET`.

A column is required when it is not nullable and nothing fills it in. These fill a column in, so it stays optional in `orm.input`:

| Backend | Optional though not nullable |
| --- | --- |
| Django | `default`, `db_default`, `blank=True`, `editable=False`, `auto_now`, `auto_now_add`, a `GeneratedField` |
| SQLAlchemy | `default`, `server_default` (`FetchedValue()`, `Computed` and `Identity` included), an autoincrement key, `version_id_col`, a mapped dataclass's `default_factory` |
| Tortoise | `default`, `db_default`, `auto_now`, `auto_now_add`, a generated key |

A column your resolver, a repo hook, or an event listener fills in looks required to the library. Leave it out with `exclude=`, or declare the default on the model.

Both take `include`, `exclude`, `exclude_pk` (default `True`), and `name`. They skip relations, every column that names a row (the primary key, and the keys and parent links a Django multi-table or SQLAlchemy joined-table child inherits), sensitive-looking names, and names starting with `_`, unless `include=` names them. `exclude_pk=False` brings the row keys back.

They also leave out the foreign key a link sets, such as `author_id`, and both columns of a Django `GenericForeignKey`, unless `include=` names it. As a plain value that key is written without the related repo's `scope_query` or `can_link`. Name it only where the resolver checks the row, or use a [node input](#node-mutation-inputs), whose links go through the related repo.

## Declaring fields

A field is either resolved by the library or written by you. A `strawberry.field` without a resolver on a relation only adds its options to the field the library builds.

### The two kinds of field

The name is the contract. `eager` never sees the parent row, so it folds into one query for every parent. `lazy` is your resolver, once per parent row.

| | You supply | Runs | Receives |
| --- | --- | --- | --- |
| `orm.field.eager()` | metadata, or nothing | while the prefetch is built | — |
| `orm.field.eager(fn)` / `scope=` | a narrowing | while the prefetch is built | `(query, info)` |
| `orm.field.lazy` | the resolver | once per parent | `(self, info)` |
| `orm.field.lazy(using=[...])` | the resolver, and the relations it reads | once per parent | `(self, info)` |
| `@orm.field.computed(using=[...])` | a value derived from the row | once per parent | `(self, info)` |

`using=` belongs on `lazy` and `computed`. An eager field hides nothing: the library writes it from the selection set, or your scope hands back a query.

```python
@orm.type(Post)
class PostType:
    title: auto
    author: UserType
    body: auto = orm.field.eager(permission_classes=[IsAdmin], description="Post body")
    tags: list[TagType] = orm.field.eager(filters=TagFilter, order=TagOrder)

    @orm.field.eager
    def comments(select, info) -> list[CommentType]:
        return select.where(Comment.is_public.is_(True))

    @orm.field.lazy
    def recent(self, info: strawberry.Info) -> list[CommentType]:
        return select(Comment).where(Comment.post_id == self.id)

    @orm.field.lazy(using=["author"])
    def byline(self, info: strawberry.Info) -> str:
        return f"by {self.author.name}"

@orm.type(User)
class UserType:
    posts: list[PostType] = orm.field.eager(
        lambda select, info: select.where(Post.is_published.is_(True))
    )
```

A scope takes the name of the relation it narrows: `comments` scopes `Post.comments`. Hand `eager` a callable that takes `self` and the class fails to build:

```
TypeError: posts(self, ...) is not a scope: a scope receives (query, info)
and never sees the parent row. Use orm.field.lazy for a resolver that needs self.
```

It also rejects a `lazy` resolver without `self`, a scope with no type on the annotation or the function, and `scope=` on a field that is not a relation.

`@orm.field.eager` and `name = orm.field.eager(fn)` are the same call. The decorator takes the type from the return annotation; the assignment takes it from the variable annotation. A scope used by two types has to be the assignment form.

With `batch_relations` on (the default), Django and SQLAlchemy collapse most `lazy` relation resolvers that return a query into one statement per query shape. Tortoise has no such rewrite. The counts below are the same query with `PostType.scope_rows` hiding drafts:

| `UserType.posts` written as | Queries | Drafts hidden |
| --- | --- | --- |
| `posts: list[PostType]` | 2 | yes |
| `orm.field.eager(...)` with a scope | 2 | yes |
| `orm.field.lazy` returning a query | 3 | yes |
| `orm.field.lazy` returning `list(...)` | 5 | no |

The last row is the one that leaks. A scope receives a query and returns a query, so it cannot drop the child type's `scope_rows`. Return a `list` and the scope is gone. Use `lazy` when the query depends on the parent row or on `info`. What the batcher refuses to rewrite, and the warning `lazy_resolution` logs when a field falls back to one query per parent: [Relation batching](docs/behavior.md#relation-batching).

#### `on=` — a field named something other than its relation

The field name is the relation name, so a relation backs one field. `on=` names the relation, and the GraphQL field can have any name. One relation can have several views:

```python
@orm.type(User)
class UserType:
    published: list[PostType] = orm.field.eager(
        on="posts", scope=lambda select, info: select.where(Post.is_published.is_(True))
    )
    drafts: list[PostType] = orm.field.eager(
        on="posts", scope=lambda select, info: select.where(Post.is_published.is_(False))
    )
```

There is no inference from `published_posts` to `posts`. A name that is not a relation fails when the type is defined:

```
ValueError: UserType.published: on='postz' names the relation this field is
served from, but User has no relation 'postz'. Did you mean 'posts'?
```

Where a backend cannot serve the view eagerly, the error says so when the type is defined and points at `orm.field.lazy`.

| Backend | Two views of one relation |
| --- | --- |
| Django | Yes. Each view loads into its own attribute. |
| SQLAlchemy | Yes for a to-many joined on the parent's primary key alone. No through an association table, over a to-one, or over a relation joined on another column or with a narrowed `primaryjoin`. The batcher collapses the per-parent statements. |
| Tortoise | No. Refused when the schema is built. |

#### `using=`

`using=` names relations a resolver reads that the selection set does not show, so they load with the parent. `"author.posts"` walks both; Django's `"author__posts"` means the same. Each hop is scoped as if the client had selected it. A hidden row reads as `None` for a to-one and is missing from a list. On Django a hidden row behind a non-nullable foreign key raises `RelatedObjectDoesNotExist`; read it with `getattr(self, "author", None)`.

```
ValueError: PostType.byline: Post has no relation 'athor'. Did you mean 'author'?
```

A `using=` path is checked again before the resolver runs, and read again under its scopes when something else has filled it. [What the check covers](docs/behavior.md#telling-the-optimizer-what-to-load).

#### Metadata arguments

| Argument | Meaning |
| --- | --- |
| `scope=` | Narrow this relation. The keyword form of handing `eager` a `(query, info)` callable. Runs after the related type's `scope_rows`. |
| `on=` | Relation the rows come from, when the field has another name. |
| `filters=` / `order=` | Add `filter` and `order` arguments. |
| `permission_classes=` | Checked around the library's resolver. `scope=` still applies. |
| `disable_optimization=True` | Skip optimization for this field. |
| `description=` / `deprecation_reason=` | Forwarded to Strawberry. |
| `tags=` | Schemas this field belongs to. [tags](#several-schemas-from-one-set-of-types-tags). |

### List fields

`orm.field.eager()` builds a root list from the model of the return type. `list[T] | None` and `Optional[list[T]]` are lists too: the field takes `filter` and `order`, and a resolver may return `None`.

```python
@strawberry.type
class Query:
    users: list[UserType] = orm.field.eager()

    @orm.field.lazy
    def active(self, info: strawberry.Info) -> list[UserType]:
        return select(User).where(User.is_active.is_(True))
```

Return the query. `session.scalars(...).all()` materializes it, and nothing below that field is eager-loaded or scoped by the optimizer.

### Rows a resolver already fetched

A resolver that returns rows rather than a query gives the optimizer nothing to add to the query. The rows are enough: their relations are loaded onto them, and a value just set in memory is kept.

```python
@strawberry.field
def create_post(self, info: strawberry.Info, ...) -> PostType:
    return session.scalars(insert...returning).one()
```

Rows that never pass through a return value go through `orm.optimize(data, info)`. It accepts a query, an instance, or a list, returns anything else untouched, and drops instances `scope_rows` rejects (`None` for one instance). `at="data"` re-roots the selection; a wrong `at` loads nothing and raises nothing. [What it walks](docs/behavior.md#rows-a-resolver-already-fetched).

## Filters and ordering

A filter narrows rows inside a type's query. It does not replace `scope_rows`. A filter through a relation (`object:`) sees only rows that type's `scope_rows` and the relation's `scope=` allow, so it cannot confirm a value on a row the caller cannot read.

```python
UserFilter = orm.filter(User)

@orm.type(User, filters=UserFilter)
class UserType:
    id: auto
    name: auto
    email: auto
```

```graphql
{ users(filter: { field: { name: { exact: "Alice" } } }) { id name } }
```

The filter covers the columns and relations the type shows. A column the type leaves out is not filterable. `orm.schema()` works this out per schema, so an admin schema can filter on a column a public schema hides even when both use the same `orm.filter(User)`. A `strawberry.Schema` gets the inputs uncut. A `@strawberry.field` resolver of your own that takes the filter does not narrow it to what the resolver returns.

Register a related model's filter first, or `object:` cannot reach it. `orm.schema()` refuses a schema that uses two builds of one model's filter. The same rule applies to `orm.order()` and `orm.group()`.

```graphql
{ posts(filter: { object: { author: { field: { name: { exact: "Alice" } } } } }) { title } }
```

Across a to-many relation, `count` asks how many related rows match. `where` is the related type's own filter and is optional; the bounds are `exact`, `gte`, `lte`, `gt` and `lt`, at least one is required, and all that are set must hold. Only rows the caller can see are counted. [How counts work](docs/behavior.md#counting-related-rows).

```graphql
{ users(filter: { object: { posts: { count: {
    where: { field: { isPublished: { exact: true } } }, gte: 2
} } } }) { name } }
```

`aggregate` bounds the `sum`, `avg`, `min`, `max` or `median` of the related rows' columns the same way. [How totals work](docs/behavior.md#bounds-on-totals-of-related-rows).

```graphql
{ users(filter: { object: { posts: { aggregate: {
    where: { field: { isPublished: { exact: true } } }, sum: { wordCount: { gte: 5000 } }
} } } }) { name } }
```

`compare` tests a column against another column of the same row, or against one of the row an `object` hop came from (`outer`). [How comparisons work](docs/behavior.md#comparing-columns).

```graphql
{ loans(filter: { compare: { field: "signedAt", lte: { field: "openedAt", plus: "P30D" } } }) { id } }
{ loans(filter: { object: { payments: { compare: {
    field: "receivedAt", gt: { outer: { field: "closedAt" } }
} } } }) { id } }
```

`project=` limits which relations appear and how deep traversal goes. `None` includes every relation with a registered filter, `{}` is scalar lookups only, `{"author": {}}` includes `author` as a leaf, and `{"post": {"author": {}}}` allows one more hop.

The shape is a recursive `@oneOf` of `field`, `all`, `any`, `not`, and `oneOf`. String lookups: `exact`, `neq`, `contains`, `iContains`, `startsWith`, `iStartsWith`, `endsWith`, `iEndsWith`, `inList`, `notInList`, `isNull`. `regex` and `iRegex` are off. `enable_regex_filters=True` turns them on and raises `ValueError` on Tortoise. [Which patterns are refused](docs/behavior.md#filter-shape).

### Ordering

```python
UserOrder = orm.order(User)
```

```graphql
{ users(order: [{ field: { name: ASC } }, { field: { email: DESC } }]) { name email } }
```

Values: `ASC`, `DESC`, and each with `_NULLS_FIRST` or `_NULLS_LAST`. Register related order types first. An `order` list longer than `max_order_entries` (default 10) is refused before any SQL is built.

`objects:` sorts by the whole set of a to-many relation's rows. The set leaves out rows the caller cannot see. [How the set is compared](docs/behavior.md#order-by-a-set-of-related-rows).

### Ordering into a scoped type

Ordering through a relation into a scoped type leaks the hidden sort key: every row has a place in the sequence. `orm.schema()` refuses to build.

```
Cannot order by Post.author: User is scoped by scope_rows, so ordering would
rank rows the caller cannot read. Order by a column on Post, or pass
allow_scoped_ordering=['author'] when building the order type for Post if every
readable Post is guaranteed to have a readable User.
```

Three ways forward: order by a column on the row itself, pass `allow_scoped_ordering=["author"]` when every readable parent is guaranteed a readable related row, or write an `@order_field` and own the decision. `allow_scoped_ordering=True` allows every relation that order input can sort through. `objects:` is not checked, because the set it sorts by already leaves hidden rows out. A `strawberry.Schema` skips the build check and refuses the order when the query runs, telling the client only that the rows are scoped. [Which scopes count](docs/behavior.md#ordering-into-a-scoped-type).

## Custom filters and ordering

`@orm.filter_type` and `@orm.order_type` add fields `orm.filter()` cannot derive. `auto` is a generated lookup. `@filter_field` and `@order_field` are yours.

```python
from strawberry_orm import filter_field, auto

@orm.filter_type(User)
class UserFilter:
    name: auto

    @filter_field
    def search(self, value: str, query):
        from sqlalchemy import or_
        return query.where(or_(User.name.ilike(f"%{value}%"), User.email.ilike(f"%{value}%")))
```

The method takes `value` (annotated; that annotation is the GraphQL input) and `query`, and returns the query. `info` is optional. At the top of a filter, or in a top-level `all`, it narrows the field's own query. Under `not`, in `any` or `oneOf`, or through `object:`, it receives a fresh query over its model and the rows it keeps are matched by primary key. A custom value is not counted toward `max_in_list_size`; cap a list yourself.

Combine it with a column lookup through `all`, because the input is `@oneOf`:

```graphql
{ users(filter: { all: [{ search: "john" }, { field: { email: { contains: "example.com" } } }] }) { name } }
```

`@order_field`, `@group_field`, and the Django and Tortoise spellings of the query: [Custom filters](docs/behavior.md#custom-filters-and-ordering).

## Grouping and aggregation

Both are arguments of a connection. Register the group type and pass it to `@orm.type`. The connection then has `aggregates`, `groups`, and aggregate data on `pageInfo`.

```python
OrderGroupBy = orm.group(Order)

@orm.type(Order, filters=orm.filter(Order), order=orm.order(Order), group=OrderGroupBy)
class OrderNode(relay.Node):
    id: relay.NodeID[int]
    status: auto
    amount: auto

@strawberry.type
class Query:
    orders: ORMListConnection[OrderNode] = orm.connection.eager()
```

```graphql
{
  orders(groupBy: [{ field: { status: true } }], first: 100) {
    groups { key { status } aggregates { count sum { amount } } edgeIndices }
    edges { node { status amount } }
  }
}
```

Aggregates over the filtered result are `count`, `sum`, `avg`, `median`, `min`, and `max`, on the columns the type shows. `median` over the result set is PostgreSQL only. Page aggregates in `pageInfo` cover the page.

A `groupBy` longer than `max_group_by_entries` (default 10), a connection that makes more than `max_groups` groups (default 100), or an `objects:` key holding more than `max_group_key_rows` related rows (default 100) is refused.

`object:` groups by a related row and counts a row once per distinct related key. `objects:` groups by the whole set, so each row is in one group. Date fields take `interval: DAY | WEEK | MONTH | QUARTER | YEAR`. Two node types over one model that both group need connection types of their own, or `orm.schema()` refuses the duplicate name. [Keys, intervals, and `@aggregate_field`](docs/behavior.md#grouping-and-aggregation).

## Connection fields

Relay connections use the same two names. At a query root the connection is eager and covers the table. On an `@orm.type`, `orm.connection.eager()` serves the parent's relation and takes every parent's page in one query. `orm.connection.lazy` is one query per parent, and it is the form a many-to-many has to use: a many-to-many is refused when the type is defined, because the parent key lives in the association table.

```python
from strawberry_orm.relay import ORMListConnection

@strawberry.type
class Query:
    posts: ORMListConnection[PostType] = orm.connection.eager()
    published: ORMListConnection[PostType] = orm.connection.eager(
        scope=lambda select, info: select.where(Post.is_published.is_(True))
    )

@orm.type(User)
class UserType:
    @orm.connection.lazy(ORMListConnection[PostType])
    def posts(self, info: strawberry.Info) -> list[PostType]:
        return select(Post).where(Post.author_id == self.id)
```

A connection on a plain `@strawberry.type` is a root connection wherever it sits. `scope=` narrows `edges`, `totalCount`, and `aggregates`. Filters and ordering run before the slice.

The page is cut in the database. `first: 50` reads 51 rows, `totalCount` is a separate count sent only when it is selected, and `last` counts first to find its window. `first`, `last`, and a missing page size are capped at `max_results` (100, or `relay_max_results`) and at `default_query_limit` when that is smaller. `totalCount` still counts every row.

Three answers differ from Strawberry's `ListConnection`:

- `before` without `first` or `last` reads one page from the start.
- `last: 0` returns no edges.
- A cursor before the first row is refused: `Argument 'after' cannot point before the first item.`

These are still read whole and sliced in Python: a resolver that returns rows rather than a query, and, on SQLAlchemy, a join that can repeat a row and was already limited, has a second `FROM`, or selects more than one entity. [How the page is cut](docs/behavior.md#connection-fields).

`orm.connection.eager()` takes `name`, `description`, `deprecation_reason`, `extensions`, and `max_results`. Any other keyword raises `TypeError`. A connection type of your own derives from `ORMListConnection`; one that would slice in Python is refused. A field declared with Strawberry's `relay.connection` is paged the same way, and its rows are held to `scope_rows` before anything counts them. Return the rows. A resolver that builds its own connection is refused when the schema is built.

```python
def recent(info: strawberry.Info):
    return select(User).order_by(User.created_at.desc())

@strawberry.type
class Query:
    users = orm.connection(ORMListConnection[UserNode], resolver=recent)
```

The resolver does not take `filter` or `order`. Both are applied to the query it returns. Arguments of its own are passed through.

## Building the schema

### `orm.schema()`

```python
schema = orm.schema(query=Query, mutation=Mutation)
schema = orm.schema(query=Query, extensions=[MyExtension()])
schema = orm.schema(query=Query, optimizer=False)
```

The optimizer is on by default. It executes query objects, eager-loads what the selection set asks for, and applies `scope_rows`. `schema_class=` builds a subclass of `strawberry.Schema` with the same extensions.

A `strawberry.Schema` gets `scope_rows` only from `extensions=[orm.optimizer_extension()]`. Without it, a row of an `@orm.type` is refused as it is served. Relay `node()` fields work in every schema `orm.schema()` builds. Build a plain `strawberry.Schema` from the same `Query` only after `orm.schema()` has built it once.

`orm.schema()` refuses two generated types of one name that differ: two `orm.filter(Post)` with different columns, two `orm.ref(Post)` offering different operations, two grouped connections over one model. The error names the field and what differs. Build one, or set `name=`.

#### Several schemas from one set of types: `tags`

A field with no tags is in every schema. A tagged field is in each schema built for one of its tags.

```python
from strawberry_orm import tags

@orm.type(User)
class UserType:
    id: auto
    name: auto
    email: auto = orm.field.eager(tags="internal")

@strawberry.type
class Query:
    users: list[UserType] = orm.field.eager()

    @strawberry.field(metadata=tags("internal"))
    def health(self) -> str: ...

public = orm.schema(query=Query, tags="public")
internal = orm.schema(query=Query, tags="internal")
```

Every `orm.field`, `orm.connection`, `orm.node`, and `orm.payload` helper takes `tags=`. Anything declared with Strawberry takes `metadata=tags(...)`. Building fails, naming the field, when a hidden argument or input field has no default, or when every field of a type is hidden. Tags are stored under `strawberry_orm.TAGS_KEY`. Filter inputs are cut to the fields the tagged schema still serves. [Arguments, extensions, and projections](docs/behavior.md#several-schemas-from-one-set-of-types-tags).

## Data / errors payloads

`orm.payload` answers with `data` or `errors` instead of a GraphQL error. Set `payload=` on the ORM.

```python
from strawberry_orm import PayloadPolicy

orm = StrawberryORM.for_django(
    payload=PayloadPolicy(errors=ErrorsObject, on_error=ErrorsObject.from_exception),
)

@strawberry.type
class Query:
    @orm.payload.query
    def recent_users(self) -> list[UserType]:
        return User.objects.order_by("-created_at")
```

`recentUsers` returns `RecentUsersPayload`. Pass `name=` to choose it. Exactly one of `data` and `errors` is set. Rows under `data` are eager-loaded. `on_error` receives the exception and returns your errors type; re-raise anything that should stay a GraphQL error. `handles=(ValidationError,)` catches only those, so anything else keeps its traceback. `types="app.api.graphql.objects"` resolves return annotations against that module.

`orm.payload.mutation` takes `input_mutation=True`. `orm.payload.connection` puts a Relay connection under `data`. [The converter, and connections](docs/behavior.md#data--errors-payloads).

## Mutations

Write the mutation yourself. Have the library build the input and, for an upsert, apply it. A model a client can write needs a repo whose `scope_query` matches its `scope_rows`; build its type from the repo and they are [one and the same](#one-scope-for-reads-and-writes-ormtypepostrepo).

```python
from strawberry_orm import AbstractRepo

def immutable(name, where, **meta):
    return {
        "_meta": {
            "name": name, "immutable": True, "create": True,
            "upsert": {"where": where}, **meta,
        }
    }

person = immutable("Person", ["ssn", "dob"])
person["events"] = immutable("Event", ["kind", "occurred_on"])

class PersonRepo(AbstractRepo):
    model = Person

    def scope_query(self, query, info):
        return query.where(Person.tenant_id == info.context["tenant_id"])

orm = StrawberryORM.for_sqlalchemy(
    dialect="postgresql",
    session_getter=lambda info: info.context["session"],
    repos={Person: PersonRepo, Event: PersonRepo},
)
PersonInput = orm.mutations.upsert_node_input(
    model=Person, project=person, name="PersonInput"
)

@strawberry.type
class Mutation:
    @strawberry.mutation
    def save_person(self, info: strawberry.Info, input: PersonInput) -> PersonNode:
        return orm.apply_upsert(input, info)  # await it where the backend is async
```

`orm.mutations.create_node_input()` and `update_node_input()` build a catch-all `@oneOf` over every Relay node, and you write the resolver. `upsert_node_input()` builds one model's `{where, create}` root, and `apply_upsert` runs it.

### Writes do not apply `scope_rows`

`scope_rows` narrows what a caller reads. `apply_upsert` and `apply_ref_list` look rows up through the model's repo, so a writable model needs an `AbstractRepo` whose `scope_query` narrows the query as its `scope_rows` does. Without one, a client can update, link, or re-point any row by its id, and a match on `where` reports whether a hidden row holds those values.

The simplest way to keep them in step is to have one: build the model's type from its repo, `@orm.type(PostRepo)`, and `scope_query` scopes reads too. [One scope for reads and writes](#one-scope-for-reads-and-writes-ormtypepostrepo).

`scope_query` narrows with conditions. A limit, offset, or fetch is refused, and `.limit(0)`, `[:0]`, and `.none()` hide every row.

A subclass with no repo of its own is written through the model's. A subclass with its own repo is written through that one, and the base's `scope_query` and `can_*` still apply. [Which repo owns a proxy, a multi-table child, or a joined-table subclass](docs/behavior.md#writes-do-not-apply-scope_rows).

A unique constraint compares every row, hidden ones included. Creating a row with an email another tenant already has comes back as `The database refused the write`, and any other email succeeds, so a client can test whether a value is taken. Where that is sensitive, make the constraint per tenant.

### Write inputs follow the model

A generated create, update, or `where` input is built from the model. It offers every column `exclude=` does not hide, including one the type never declares. Matching on it is a read: with `where: True`, a client who can reach the row can send `salary` and learn from match or no match whether that is the value. List the fields `_meta.create`, `_meta.update`, and `_meta.upsert.where` may use, or `exclude=` the column on the type, which leaves it out of every generated input.

### Related list inputs (`orm.ref`)

```python
TagRef = orm.ref(
    Tag,
    create=orm.input(Tag, include=["name"]),
    update=UpdateTagInput,
    unlink=True,
    delete=True,
)
```

The input is a `@oneOf`. `update` is always there (an id-only input is built when you pass none). `create`, `unlink`, and `delete` appear when you ask for them. The list is a patch: items you leave out stay. Apply it with `orm.apply_ref_list(parent, "tags", refs, info)`, one unit of work, so a refusal part way leaves nothing written. `unlink` and `delete` act only on rows currently in the relation; any other id raises `UpsertNotFoundError`.

`authorize(action, model, obj_id, info) -> bool` is an extra per-item check. An item it denies is skipped. An item it allows still has to pass the repo's `scope_query` and `can_*`. It is never asked about a row the repo hides. [What `authorize` is told, and soft delete](docs/behavior.md#related-list-inputs-ormref).

### Node mutation inputs

`project=` is a path-shaped dict. Root keys are model names, nested keys are relations, and `_meta` configures that subtree.

```python
project = {
    "_meta": {"create": True, "update": ["title"], "upsert": {"where": ["id"]}},
    "tags": {"_meta": {"create": True, "unlink": True}},
}
```

A `_meta` that names none of `create`, `update`, `upsert`, `unlink`, and `delete` offers `create` and `update` (`create` alone when `immutable`). One that names any of them offers only those. Relations you leave out are absent from the input. `unlink` and `delete` are opt-in.

Columns the model's `@orm.type(..., exclude=[...])` hides are left out, and so are columns a type over a base model hides. Foreign key columns are written through their relation, so they are left out too, as are both columns of a Django `GenericForeignKey` and the columns that name a row. Naming one in `_meta.create`, `_meta.update`, or `_meta.upsert.where` raises `ValueError`. Sensitive-looking relations (`roles`, `groups`, `permissions`) are left out unless `project=` names them.

A `create` requires the columns [`orm.input` does](#orminputmodel-and-ormpartialmodel); an `update` requires only `id`. Columns the projection's `upsert.where` can match on stay optional in `create`, because a row created on a miss takes them from `where`. A link is always optional, even over a foreign key that is not nullable: the same input also creates rows nested under a parent, which sets the key itself. Where a hook fills a column in, list the other columns in `_meta.create`.

A delete also has to be allowed for every row that goes with it, through a declared `CASCADE`. A cascade that exists only in a migration is not seen. [delete-orphan, `onReplace`, and which rows are asked](docs/behavior.md#narrowing-the-input-with-project).

#### Upserting with `_meta.upsert`

`_meta.upsert.where` adds an `upsert` arm. A list of names makes those fields required, and a row matches when all of them do. `where: True` exposes every writable scalar plus `id` as optional, and the match uses the ones that were sent. Each is a column a client can probe ([write inputs follow the model](#write-inputs-follow-the-model)).

`upsert_node_input(model, project, name)` builds that model's subtree as a root. `project` must declare `_meta.upsert.where`. Every generated input class carries its model as `__orm_model__`.

#### What a match does: `onMatch` and `immutable`

| `onMatch` | A matched row | Nested rows under it | Generated input |
| --- | --- | --- | --- |
| `"UPDATE"` (default when `_meta.update` is set) | updated from `update` | applied from `update` | `{where!, create, update}` |
| `"IGNORE"` (default otherwise) | left alone | not applied | `{where!, create}` |
| `"APPEND"` | left alone | applied from `create`, with the matched row as parent | `{where!, create}` |

`create` is in the input only where the projection names `_meta.create`. `onMatch: "UPDATE"` requires `_meta.update`.

`immutable: True` is a row written once. It removes `update`, `unlink`, `delete`, and `onReplace`, and matches with `"APPEND"` unless you set `onMatch: "IGNORE"`. Combining it with any of those keys raises `ValueError`, as does `onMatch` without `where`.

Sending a single link for a row that turns out to match is a validation error. `onMatchLinks: "IGNORE"` (with `onMatch: "APPEND"`) skips it. To link an existing row and never create one, give its projection `{"upsert": {"where": ["id"]}}` and neither `create` nor `update`. `where.id` takes a raw primary key or a Relay global id.

`maxVisits: N` caps how many times the model may appear on one nesting path. It is checked before anything is written, and it is unbounded until you set it.

#### Inputs that are no column: `_meta.inputs`

`_meta.inputs` adds fields to the create input that are no column, such as where the row's data came from. The annotation is used as given: `ProvenanceInput` is required, and `ProvenanceInput | None` may be left out. They join the create input wherever it is generated, and no other input. A projection that names `inputs` needs a create operation. A name the model already has as a column or relation raises `ValueError`.

The values never reach the row. `on_before_create`, `can_create`, and the model do not see them. The repo's `on_inputs(instance, inputs, info)` does. `inputs` maps each declared input that was sent to its value, and an explicit `null` arrives as `None`. Nothing sent means the hook is not called.

```python
@strawberry.input
class ProvenanceInput:
    source: str

person = immutable("Person", ["ssn", "dob"], inputs={"provenance": ProvenanceInput})

class PersonRepo(AbstractRepo):
    model = Person

    def on_inputs(self, instance, inputs, info):
        info.context["session"].add(
            Provenance(person_id=instance.id, source=inputs["provenance"].source)
        )
```

`on_inputs` runs once the row and every row nested under it are written, so a nested row's call comes before its parent's. It runs for a row the write creates, and for a row an upsert matches with `onMatch: "APPEND"`, after the appended rows. Under `"UPDATE"` and `"IGNORE"` a match applies nothing from `create`, so nothing is handed over. It runs inside the write's unit of work. It may be `async` on an async SQLAlchemy session and on Tortoise.

A `create_node_input()` root is applied by your resolver, which reads these fields itself.

#### Applying an upsert

`orm.apply_upsert(input, info, *, authorize=None)` runs an input from `upsert_node_input()` and returns the matched or created row. Await it on an async SQLAlchemy session, in an async Django resolver, and always on Tortoise.

For each upsert: the lookup uses the sent `where`, scoped to the parent when nested, through `scope_query`. A miss with `create` inserts `create` merged with `where` (except `id`), through `on_before_create`, `can_create`, and `on_after_create`. A `where` field that `create` does not offer cannot be sent together with `create`. A miss without `create` raises `UpsertNotFoundError`. A match follows `onMatch`.

The payload is validated before the first write: operations the projection does not allow, an empty `where`, a nested item that sets the foreign key back to its parent, and `maxVisits`. The same checks hold for a payload built in Python. The write is one unit:

| Backend | Unit of work |
| --- | --- |
| SQLAlchemy | A savepoint of your session. It does not commit. |
| Django | `transaction.atomic()` on the model's write database, through `sync_to_async` in an async context. |
| Tortoise | `in_transaction()` on the connection the model's rows are written to. |

Django's `atomic()` and Tortoise's `in_transaction()` commit when they are the outermost transaction, and become a savepoint inside one you opened.

`UpsertValidationError` (a `ValueError`) is a payload the projection refuses. `UpsertNotFoundError` (a `LookupError`) is a missing row. `PermissionError` is a denial. Inside an upsert every denial raises, so a write is never partly applied. A plain `apply_ref_list` item that `authorize` denies is skipped instead.

`find_for_upsert`, `can_upsert`, and `on_match`: [Upsert hooks](docs/behavior.md#applying-an-upsert).

#### Writes and read replicas

While `apply_upsert` or `apply_ref_list` runs, `strawberry_orm.is_writing()` is true and every read the write makes goes where the write goes. A lagging replica would let a revoked grant pass `can_update`.

| Backend | What you do |
| --- | --- |
| Django | Nothing. A router of the library's answers `db_for_read` with your routers' `db_for_write` during a write. `.using("replica")` still reads there. |
| Tortoise | The same, among the routers given to `Tortoise.init()`. `using_db=` still wins. |
| SQLAlchemy | Your `Session.get_bind` sends reads to the primary while `is_writing()` is true. A session that binds a select and an update to different databases is refused with `TypeError` before the write reads anything. |

[A `get_bind` that does this](docs/behavior.md#writes-and-read-replicas).

#### A write saves what it set

An update writes the fields the input set, what `on_before_update` returned, every column assigned on the row since it was read, and the columns the ORM stamps on a save. Nothing else, so a column another request changed in between keeps that change. A row deleted in between stays deleted: the write is refused as `The database refused the write`, and nothing it did is kept.

The checks are not run again at save time, and nothing locks the row. Where that window matters, lock in `scope_query` (`select_for_update()` on Django and Tortoise, `with_for_update()` on SQLAlchemy). A JSON value changed in place does not count as assigned: assign a new value. On Django the save names its `update_fields`, so a `save()` override that sets a column of its own has to add it there. [What is included](docs/behavior.md#a-write-saves-what-it-set).

#### Write hooks run before the checks

`on_before_create` and `on_before_update` run before `can_create` and `can_update`, so a hook can fill in what the check reads. They see the client's data before anything has approved it. Keep side effects such as mail for `on_after_*`, which run once the whole write has passed and the database has accepted it. A commit can still fail after them. [Order and async](docs/behavior.md#write-hooks-run-before-the-checks).

#### Batched writes: `batch_writes`

By default each item of a list looks its row up, and writes it, when it is reached. With `batch_writes=True`:

- the rows a list's upserts match and the rows its items name by `id` are read before its first item is written: one statement for each model and set of `where` fields, through the same `scope_query`;
- the write's updates, links and new rows are put off, and written together: one `UPDATE` for each table and set of columns, one insert for each link table, and, where the database hands back the keys of a multi-row insert, one for each table's new rows. They are written before the next statement that reads, the write's own or a hook's; before a new row's key is needed or the row is handed to a hook the repo overrides; and as the write ends.

Items are still processed one at a time, in order, with the same checks and hooks in the same order. Each row is written as it would have been alone, and a write still lands whole or not at all. On SQLite, a post upsert carrying 200 comment updates and 200 tag upserts, 100 of them new, ran 901 statements per row and 6 batched on Django; SQLAlchemy and Tortoise, inserting each new tag on its own there, ran about 105. Updating 200 comments by key through `apply_ref_list` ran 400 per row and 2 batched.

A write that can change what a later item finds makes that item look its row up again: an update to a field it looks up by, a created row holding its values, a row moved into the list, and any delete. A row a hook writes itself is not seen by the lookups already read, so leave it off where an `on_before_*` or `can_*` hook writes rows a later item looks up.

Some rows are still written as each is reached: on Django and Tortoise, those of a model that saves itself its own way (`save()` overridden, save receivers or listeners, a Django multi-table row); those a repo's own `_save` or `_create` writes, and an update to a column a unique constraint covers, so a value one item frees is free for the next. Tortoise inserts each new row as it is created, and so does SQLAlchemy on SQLite. A write refused for two reasons may report the one found later.

To read the rows your own way, override `find_many_for_upsert(model, lookups, info)` or `_get_many(model, pks, info)`; `scoped(model, info)` is the model's query under `scope_query`, to start from. A repo overriding only `find_for_upsert` or `_get` keeps its per-row lookups. [What is batched, when it is written, and the overrides](docs/behavior.md#batched-writes-batch_writes).

### A resolver that writes the row itself

`orm.input` builds the input. The write, and its scoping, are yours.

```python
CreatePostInput = orm.input(Post, include=["title", "body"])

@strawberry.mutation
def create_post(self, info: strawberry.Info, input: CreatePostInput) -> PostType:
    post = Post(title=input.title, body=input.body)
    ...
    return post
```

Leave foreign keys out of `include`. Set the relation after the resolver has checked that the related row is one the caller may link.

`orm.create`, `orm.update`, and `orm.delete` build a field with no resolver. Each raises `DeprecationWarning`. They write nothing and ask no repo.

## Relay integration

Extend `relay.Node` and type the id as `relay.NodeID[int]`.

```python
@orm.type(User, filters=orm.filter(User), order=orm.order(User))
class UserNode(relay.Node):
    id: relay.NodeID[int]
    name: auto
```

A field typed as an interface or a union returns each row as the type over its model. Two types over one model refuse the row rather than pick one: return `strawberry.cast(PublicUser, row)`, and cast inside the resolver. A cast does not outlive the execution. [What the optimizer loads for a cast](docs/behavior.md#relay-node-types).

### Node mutations

`orm.mutations.create_node_input()` and `update_node_input()` build the catch-all inputs. The resolver is yours. The shape of `project=` is under [Node mutation inputs](#node-mutation-inputs).

## Async usage

| Backend | What runs |
| --- | --- |
| Django | `django_async_safe=True` (the default) wraps generated resolvers in `sync_to_async` when an event loop is running. |
| SQLAlchemy | A sync `Session` or an `AsyncSession`, from `session_getter`. |
| Tortoise | Async. `async def` resolvers, and `await` ORM calls. |

Sync `@orm.field.lazy` resolvers are async-safe on their own. `apply_upsert` and `apply_ref_list` are sync for Django and a sync SQLAlchemy session, and awaitable for Tortoise and an async session.

With a sync SQLAlchemy session under `schema.execute`, the library's reads run on the event loop. `offload_sync_session=True` moves them to `sync_to_async`. Leave it off for in-memory SQLite. Writes are not moved. Give each request its own session.

### Your own query objects

A resolver that returns a wrapper around the ORM's query passes `to_query=` once, instead of unwrapping in every resolver.

```python
orm = StrawberryORM.for_sqlalchemy(
    dialect="postgresql",
    session_getter=...,
    to_query=lambda result, info: result.select if isinstance(result, MyQuery) else result,
)
```

It runs on every result an `orm.field`, `orm.connection`, or `orm.payload` resolver returns, before the library decides between a query and rows. `info` is `None` when the resolver does not take it.

## Security

Schema design decides what a client can read and write. The library's defaults:

- `orm.input()`, `orm.filter()`, `orm.order()`, and node inputs leave out sensitive-looking names (`password_hash`, `api_key`, `is_admin`, `roles`, and a name starting with `_`) unless you name them. The match is on words, so `aes_key` is left out and `secretary` stays. A session id, a date of birth, or a card's `pan` is ordinary data to many apps and stays in. `exclude=` what a type must not offer. [How a name is split](docs/behavior.md#what-the-library-does-by-default).
- Regex filters are off. Text lookups, filter depth, filter size, page size, `order`, and `groupBy` are capped. The defaults are the [options](API_REFERENCE.md#options).
- An error the ORM or its driver raises while building or running a statement reaches the client as `Invalid filter expression`, `The database refused the write`, or `Database connection failed`, with no SQL, tables, or values. The original is the exception's `__cause__`.
- With `orm.schema()`, nested loads honor `scope_rows` on every type that defines it. The ORM warns at type registration when `scope_rows` is missing.
- Ordering through a relation into a scoped type is refused when the schema is built. [Ordering into a scoped type](#ordering-into-a-scoped-type).

### Your responsibility

| Concern | The library | You |
| --- | --- | --- |
| Authentication | — | Middleware, `info.context`, permission classes. |
| Row access on reads | `scope_rows`, per type | Define it on every type a client can reach. A parent does not scope its children. |
| Row access on writes | A repo's `scope_query` and `can_*` | A repo per writable model. Build its type from it (`@orm.type(PostRepo)`) so one scope serves reads and writes, or mirror `scope_rows`. |
| Columns | Filters follow the type's fields. Write inputs follow `exclude=` | `exclude=` a column no input may write or match on. |
| Query size | Page size, `order` and `groupBy` length, group count | `default_query_limit` for root lists, and a query budget (`MaxTokensLimiter`, `QueryDepthLimiter`). |
| Custom resolvers | — | The same scoping you would write by hand. |

Strawberry's `QueryDepthLimiter` and `MaxAliasesLimiter` walk a fragment again wherever it is spread, so a few hundred tokens can take seconds before anything runs. The optimizer plans each fragment once and refuses an operation that would plan more loads than its size allows, but the limiters run first. Refuse operations with more fragment spreads than your clients send.

### Common mistakes

| Mistake | What happens |
| --- | --- |
| Parent `scope_rows` used to hide child rows, including through a join | It tests whether such a child exists. The children still load. |
| `return list(self.posts.all())` | Skips `scope_rows`. Return the query. |
| `strawberry.Schema(query=Query)` | No `scope_rows`. Use `orm.schema()`. |
| `scope_rows` with a tenant id written in the method | Every request shares it. Read `info.context`. |
| `@orm.type` over a model with `password_hash: auto` | Output types do not hide it. `exclude=` it. |
| `include=["author_id"]` on an input the resolver saves itself | The key is written with no `scope_query` and no `can_link`. |

### Production baseline

```python
orm = StrawberryORM.for_sqlalchemy(
    dialect="postgresql",
    session_getter=lambda info: info.context["session"],
    repos={Post: PostRepo, User: UserRepo},
    default_query_limit=100,
    max_filter_depth=8,
    max_filter_branches=25,
    max_in_list_size=200,
    max_order_entries=5,
    max_group_by_entries=3,
    max_groups=100,
    max_write_items=500,
)
schema = orm.schema(query=Query, mutation=Mutation)
```

`max_write_items` caps the items one `apply_upsert` or `apply_ref_list` carries, counted before anything is written. `default_query_limit` caps each connection page, each generated root list, and each root list an `@orm.field.eager()` or `orm.field.lazy(filters=..., order=...)` resolver returns as a query. A nested relation list is not capped: it returns every visible row of that parent. Make it a connection, or bound it from the root. A resolver's own query on a field with no generated filter or order is not capped either.

## Contrib

Optional plugins live in `strawberry_orm.contrib`, each behind its own extra.

### MCP: your operations as tools

`strawberry_orm.contrib.mcp` serves a schema as an [MCP](https://modelcontextprotocol.io) server. Each named operation in a document you write becomes one tool, so a client can only run what you listed.

```bash
pip install "strawberry-orm[contrib.mcp]"
```

```python
from strawberry_orm.contrib.mcp import mcp_server

server = mcp_server(schema, operations=OPERATIONS, context_getter=get_context)
app = server.streamable_http_app()
```

The document is validated against the schema when the server is built. Every call runs through the schema with your context, so `scope_rows` and permission classes apply. Add Strawberry's `MaskErrors` for exceptions your resolvers raise: here the message lands in a model's transcript. `mcp_server` adds no authentication, and warns when a server whose tools can change data is built without `auth=`. `streamable_http_app()` answers only local hosts until you pass `transport_security`.

`python cli.py mcp` serves the seeded SQLAlchemy demo schema at `http://localhost:8421/mcp`.

`graphql_tool=True` adds `graphql` and `graphql_schema`, so a client can write its own operations. Queries only, unless `GraphQLTool(allow_mutations=True)`. [Limits, `root_fields`, and introspection](docs/behavior.md#mcp-your-operations-as-tools).

## Backend options

Passed to `for_django()`, `for_sqlalchemy()`, and `for_tortoise()`. The full table, with every default, is in the [API reference](API_REFERENCE.md#options).

| Option | Default | Set it to |
| --- | --- | --- |
| `session_getter` | `None` | SQLAlchemy. The session for this request. |
| `repos` | `{}` | `{model: AbstractRepo subclass}` for every writable model. |
| `warn_missing_scope` | `True` | Warns when an `@orm.type` has no `scope_rows`. `STRAWBERRY_ORM_WARN_MISSING_SCOPE=0` turns the warning off when the option is not given. |
| `default_query_limit` | `None` | Caps connection pages and generated root lists. |
| `lazy_resolution` | `"warn"` | `"off"`, `"warn"`, or `"error"` when a relation loads per parent. |
| `enable_regex_filters` | `False` | `regex` and `iRegex`. Raises on Tortoise. |
| `batch_writes` | `False` | Read the rows a write's list items look up together, and write its rows together. |
| `max_write_items` | `None` | Caps the items one write carries. |

`enable_optimizer` defaults to `True`. `batch_relations` defaults to `True`. `offload_sync_session` (SQLAlchemy, default `False`) moves the library's reads off the event loop under async execution.

## Public exports

Signatures are in the [API reference](API_REFERENCE.md#full-export-list). The package exports:

`AbstractRepo`, `StrawberryORM`, `auto`, `UNSET`, `tags`, `TAGS_KEY`, `is_writing`, `make_ref_type`, `PayloadPolicy`, `Ordering`, `FieldDefinition`, `FieldHints`, `OptimizerExtension`, `OptimizerStore`, `LazyResolutionExtension`, `MutationPolicy`, `OperationInfo`, `OperationMessage`, `UpsertNotFoundError`, `UpsertValidationError`, `filter_field`, `order_field`, `group_field`, `aggregate_field`, `DateGroupByInterval`, `DateGroupByOption`, and the lookup inputs (`StringLookup`, `StringLookupNoRegex`, `BooleanLookup`, `IDLookup`, `IntComparisonLookup`, `FloatComparisonLookup`, `DateComparisonLookup`, `TimeComparisonLookup`, `DateTimeComparisonLookup`, `ReferenceLookup`).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT. See [LICENSE](LICENSE).
