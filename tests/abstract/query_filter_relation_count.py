"""``count`` on a relation's filter: how many related rows a parent has.

Backends supply:

``orm``                             a fresh ORM
``make_orm(**options)``             a fresh ORM with *options*
``models``                          ``User``, ``Post``, ``Tag`` and ``Comment``
``run(schema, query, variables)``   awaitable result of running *query*
``narrow``                          ``exclude``, ``(query, model, field, value)``
                                    returning *query* without the rows where
                                    *field* is *value*

The seed: Alice wrote two published posts, Bob a draft, Charlie a published
one, tagged 1, 2, 0 and 1 times. The first has two comments, the second a
reply to the first, and Alice's other post has one.
"""

import pytest
import strawberry

from strawberry_orm import filter_field
from strawberry_orm.types import auto

HELLO, GUIDE, DRAFT, RUST = (
    "Hello World",
    "GraphQL Guide",
    "Draft Post",
    "Rust Adventures",
)


def make_schema(orm, models, narrow=None, hidden=None):
    """Users, their posts, and the tags and comments of those.

    *hidden* names, by model, the ``(field, value)`` a type's scope hides.
    """
    hidden = hidden or {}

    def scoped(cls, model):
        if model in hidden:
            field, value = hidden[model]
            cls.scope_rows = classmethod(
                lambda cls, query, info: narrow.exclude(query, model, field, value)
            )
        return cls

    class TagType:
        id: auto
        name: auto

    TagType = orm.type(models.Tag, name="CTag", filters=orm.filter(models.Tag))(
        scoped(TagType, models.Tag)
    )

    class CommentType:
        id: auto
        body: auto

    CommentType.__annotations__["parent"] = CommentType | None
    CommentType.__annotations__["replies"] = list[CommentType]
    orm.type(models.Comment, name="CComment", filters=orm.filter(models.Comment))(
        scoped(CommentType, models.Comment)
    )

    class PostType:
        id: auto
        title: auto
        is_published: auto
        tags: list[TagType]
        comments: list[CommentType]

    PostType = orm.type(models.Post, name="CPost", filters=orm.filter(models.Post))(
        scoped(PostType, models.Post)
    )

    @orm.type(models.User, name="CUser", filters=orm.filter(models.User))
    class UserType:
        id: auto
        name: auto
        posts: list[PostType]

    @strawberry.type
    class Query:
        users: list[UserType] = orm.field.auto()
        posts: list[PostType] = orm.field.auto()
        comments: list[CommentType] = orm.field.auto()

    return orm.schema(query=Query)


SHOWN = {"users": "name", "posts": "title", "comments": "body"}


@pytest.fixture
def matched(run):
    """``await matched(schema, root, filter)``: the rows *filter* keeps, sorted."""

    async def _matched(schema, root, filter_):
        shown = SHOWN[root]
        result = await run(schema, f"{{ {root}(filter: {filter_}) {{ {shown} }} }}")
        assert result.errors is None, result.errors
        return sorted(row[shown] for row in result.data[root])

    return _matched


@pytest.fixture
def refused(run):
    """``await refused(schema, root, filter)``: the message *filter* is refused with."""

    async def _refused(schema, root, filter_):
        result = await run(
            schema, f"{{ {root}(filter: {filter_}) {{ {SHOWN[root]} }} }}"
        )
        assert result.errors, result.data
        return result.errors[0].message

    return _refused


def posts(count):
    return f"{{ object: {{ posts: {{ count: {count} }} }} }}"


def tags(count):
    return f"{{ object: {{ tags: {{ count: {count} }} }} }}"


PUBLISHED = "where: { field: { isPublished: { exact: true } } }"


class AbstractTestRelationCountBounds:
    @pytest.mark.parametrize(
        ("bounds", "titles"),
        [
            ("exact: 1", [HELLO, RUST]),
            ("exact: 0", [DRAFT]),
            ("gte: 1", [GUIDE, HELLO, RUST]),
            ("gte: 0", [DRAFT, GUIDE, HELLO, RUST]),
            ("gt: 1", [GUIDE]),
            ("lte: 1", [DRAFT, HELLO, RUST]),
            ("lte: 0", [DRAFT]),
            ("lt: 2", [DRAFT, HELLO, RUST]),
            ("lt: 0", []),
            ("gte: 1, lt: 2", [HELLO, RUST]),
            ("gte: 0, lte: 1", [DRAFT, HELLO, RUST]),
            ("gte: 2, lte: 1", []),
            ("gte: 1, lte: null", [GUIDE, HELLO, RUST]),
        ],
    )
    async def test_each_bound_through_a_many_to_many(
        self, orm, models, matched, bounds, titles
    ):
        schema = make_schema(orm, models)
        assert await matched(schema, "posts", tags(f"{{ {bounds} }}")) == sorted(titles)
        others = {DRAFT, GUIDE, HELLO, RUST} - set(titles)
        negated = f"{{ not: {tags(f'{{ {bounds} }}')} }}"
        assert await matched(schema, "posts", negated) == sorted(others)

    @pytest.mark.parametrize(
        ("count", "names"),
        [
            ("{ gte: 2 }", ["Alice"]),
            ("{ exact: 1 }", ["Bob", "Charlie"]),
            (f"{{ {PUBLISHED}, gte: 1 }}", ["Alice", "Charlie"]),
            (f"{{ {PUBLISHED}, exact: 0 }}", ["Bob"]),
            (f"{{ {PUBLISHED}, lte: 1 }}", ["Bob", "Charlie"]),
        ],
    )
    async def test_where_through_a_reverse_foreign_key(
        self, orm, models, matched, count, names
    ):
        schema = make_schema(orm, models)
        assert await matched(schema, "users", posts(count)) == names

    async def test_a_count_with_no_bound_is_refused(self, orm, models, refused):
        schema = make_schema(orm, models)
        for count in ("{}", "{ gte: null }", f"{{ {PUBLISHED} }}"):
            assert "at least one of" in await refused(schema, "users", posts(count))


class AbstractTestRelationCountComposes:
    async def test_under_all_and_any(self, orm, models, matched):
        schema = make_schema(orm, models)
        name = '{ field: { name: { exact: "Bob" } } }'
        one = posts("{ exact: 1 }")
        two = posts("{ exact: 2 }")
        assert await matched(schema, "users", f"{{ all: [{one}, {name}] }}") == ["Bob"]
        assert await matched(schema, "users", f"{{ any: [{two}, {name}] }}") == [
            "Alice",
            "Bob",
        ]

    async def test_inside_another_object(self, orm, models, matched):
        """Authors of a post with two tags, and of one with none."""
        schema = make_schema(orm, models)
        for count, name in (("{ gte: 2 }", "Alice"), ("{ exact: 0 }", "Bob")):
            nested = f"{{ object: {{ posts: {tags(count)} }} }}"
            assert await matched(schema, "users", nested) == [name]

    async def test_a_count_within_a_count(self, orm, models, matched):
        schema = make_schema(orm, models)
        tagged = f"where: {tags('{ gte: 1 }')}"
        assert await matched(schema, "users", posts(f"{{ {tagged}, exact: 2 }}")) == [
            "Alice"
        ]
        assert await matched(schema, "users", posts(f"{{ {tagged}, lt: 1 }}")) == [
            "Bob"
        ]

    async def test_a_related_condition_within_a_count(self, orm, models, matched):
        """Two of Alice's posts are tagged python, one of them graphql too."""
        schema = make_schema(orm, models)
        where = (
            "where: { object: { tags: { field: { name: "
            '{ inList: ["python", "graphql"] } } } } }'
        )
        assert await matched(schema, "users", posts(f"{{ {where}, exact: 2 }}")) == [
            "Alice"
        ]

    async def test_a_relation_back_to_the_same_table(self, orm, models, matched):
        schema = make_schema(orm, models)
        replies = "{ object: { replies: { count: %s } } }"
        assert await matched(schema, "comments", replies % "{ exact: 1 }") == [
            "Nice post!"
        ]
        assert await matched(schema, "comments", replies % "{ exact: 0 }") == [
            "Great guide",
            "Thanks!",
        ]
        childless = f"{{ where: {replies % '{ exact: 0 }'}, gte: 1 }}"
        assert await matched(schema, "comments", replies % childless) == ["Nice post!"]
        parents = f"{{ where: {replies % '{ gte: 1 }'}, gte: 1 }}"
        assert await matched(schema, "comments", replies % parents) == []

    async def test_through_a_to_one_that_leads_nowhere(self, orm, models, matched):
        """A comment with no parent has none to count the replies of."""
        schema = make_schema(orm, models)
        parent = "{ object: { parent: { object: { replies: { count: %s } } } } }"
        roots = ["Great guide", "Nice post!"]
        for count in ("{ exact: 1 }", "{ gte: 0 }", "{ lte: 1 }"):
            assert await matched(schema, "comments", parent % count) == ["Thanks!"]
            negated = f"{{ not: {parent % count} }}"
            assert await matched(schema, "comments", negated) == roots
        assert await matched(schema, "comments", parent % "{ exact: 0 }") == []


class AbstractTestRelationCountScoping:
    """A hidden row is not counted, or the number would tell it is there."""

    async def test_hidden_rows_are_not_counted(self, orm, models, narrow, matched):
        schema = make_schema(orm, models, narrow, {models.Post: ("title", DRAFT)})
        assert await matched(schema, "users", posts("{ exact: 0 }")) == ["Bob"]
        assert await matched(schema, "users", posts("{ gte: 1 }")) == [
            "Alice",
            "Charlie",
        ]
        draft = '{ where: { field: { title: { startsWith: "Draft" } } }, gte: 1 }'
        assert await matched(schema, "users", posts(draft)) == []

    async def test_through_a_many_to_many(self, orm, models, narrow, matched):
        schema = make_schema(orm, models, narrow, {models.Tag: ("name", "python")})
        assert await matched(schema, "posts", tags("{ exact: 1 }")) == [GUIDE, RUST]
        assert await matched(schema, "posts", tags("{ exact: 0 }")) == [DRAFT, HELLO]

    async def test_back_to_the_same_table(self, orm, models, narrow, matched):
        schema = make_schema(orm, models, narrow, {models.Comment: ("body", "Thanks!")})
        none = "{ object: { replies: { count: { exact: 0 } } } }"
        assert await matched(schema, "comments", none) == ["Great guide", "Nice post!"]

    async def test_a_scope_within_the_counts_where(self, orm, models, narrow, matched):
        schema = make_schema(orm, models, narrow, {models.Tag: ("name", "rust")})
        tagged = f"{{ where: {tags('{ gte: 1 }')}, gte: 1 }}"
        assert await matched(schema, "users", posts(tagged)) == ["Alice"]


class AbstractTestRelationCountRefusals:
    async def test_at_the_top_of_a_filter(self, orm, models, refused):
        schema = make_schema(orm, models)
        for filter_ in (
            "{ count: { gte: 1 } }",
            "{ not: { count: { gte: 1 } } }",
            "{ object: { comments: { not: { count: { gte: 1 } } } } }",
        ):
            message = await refused(schema, "posts", filter_)
            assert "only valid directly under object.<relation>" in message

    async def test_across_a_to_one(self, orm, models, refused):
        schema = make_schema(orm, models)
        message = await refused(
            schema, "comments", "{ object: { parent: { count: { gte: 1 } } } }"
        )
        assert "only valid on a to-many relation" in message


class AbstractTestRelationCountBudget:
    """What a count's ``where`` holds counts against the request's limits."""

    async def test_branches(self, make_orm, models, refused, matched):
        schema = make_schema(make_orm(max_filter_branches=2), models)
        published = "{ field: { isPublished: { exact: true } } }"
        count = "{ where: { any: [%s] }, gte: 1 }"
        within = posts(count % ", ".join([published] * 2))
        over = posts(count % ", ".join([published] * 3))
        assert await matched(schema, "users", within) == ["Alice", "Charlie"]
        assert "over 2 branches" in await refused(schema, "users", over)

    async def test_listed_values(self, make_orm, models, refused):
        schema = make_schema(make_orm(max_in_list_size=2), models)
        listed = '{ field: { title: { inList: ["a", "b"] } } }'
        filter_ = f"{{ all: [{listed}, {posts(f'{{ where: {listed}, gte: 1 }}')}] }}"
        filter_ = filter_.replace("title", "name", 1)
        assert "over 2 values" in await refused(schema, "users", filter_)

    async def test_text_lookups(self, make_orm, models, refused):
        schema = make_schema(make_orm(max_filter_text_length=5), models)
        where = '{ field: { title: { contains: "abcdef" } } }'
        assert "characters of text lookups" in await refused(
            schema, "users", posts(f"{{ where: {where}, gte: 1 }}")
        )

    async def test_depth(self, make_orm, models, refused, matched):
        """``object``, ``count`` and what is in it are a level each."""
        where = f"{{ {PUBLISHED}, gte: 1 }}"
        schema = make_schema(make_orm(max_filter_depth=2), models)
        assert await matched(schema, "users", posts(where)) == ["Alice", "Charlie"]
        schema = make_schema(make_orm(max_filter_depth=1), models)
        assert "maximum depth of 1" in await refused(schema, "users", posts(where))


class AbstractTestUnknownFilterKey:
    """A key an app adds to a filter without ``@filter_field`` is refused.

    Passed over, it would read as no condition and match every row.
    """

    @pytest.mark.parametrize(
        "filter_",
        [
            "{ hasPosts: true }",
            "{ not: { hasPosts: true } }",
            '{ any: [{ field: { name: { exact: "rust" } } }, { hasPosts: true }] }',
        ],
    )
    async def test_it_is_refused_wherever_it_is(self, orm, models, run, filter_):
        class AppTagFilter(orm.filter(models.Tag)):
            has_posts: bool | None = strawberry.UNSET

        AppTagFilter.__annotations__["not_"] = AppTagFilter | None
        AppTagFilter.__annotations__["any"] = list[AppTagFilter] | None
        AppTagFilter.not_ = strawberry.field(default=strawberry.UNSET, name="not")
        AppTagFilter.any = strawberry.UNSET
        AppTagFilter = strawberry.input(AppTagFilter, one_of=True)

        @orm.type(models.Tag, name="CTag", filters=AppTagFilter)
        class TagType:
            name: auto

        @strawberry.type
        class Query:
            tags: list[TagType] = orm.field.auto()

        schema = orm.schema(query=Query)
        known = '{ tags(filter: { field: { name: { exact: "rust" } } }) { name } }'
        assert (await run(schema, known)).data == {"tags": [{"name": "rust"}]}
        result = await run(schema, f"{{ tags(filter: {filter_}) {{ name }} }}")
        assert "AppTagFilter has no filter for 'has_posts'" in result.errors[0].message


def input_fields(schema, name):
    type_ = schema._schema.type_map.get(name)
    return None if type_ is None else {k: str(f.type) for k, f in type_.fields.items()}


class AbstractTestRelationCountInput:
    def test_the_generated_input(self, orm, models):
        schema = make_schema(orm, models)
        assert input_fields(schema, "PostCount") == {
            "where": "PostFilter",
            **dict.fromkeys(("exact", "gte", "lte", "gt", "lt"), "Int"),
        }
        assert input_fields(schema, "PostFilter")["count"] == "PostCount"

    def test_only_a_list_relation_gives_the_arm(self, orm, models):
        """No list relation leads to a user, so its filter has no ``count``."""
        schema = make_schema(orm, models)
        assert "count" not in input_fields(schema, "UserFilter")
        assert input_fields(schema, "UserCount") is None

    def test_a_projected_filter_counts_by_its_own(self, orm, models):
        orm.filter(models.Tag)
        orm.filter(models.Post)
        projected = orm.filter(models.User, project={"posts": {}})
        nested = projected._object_type.__annotations__["posts"].__args__[0]
        where = nested._count_type.__annotations__["where"].__args__[0]
        assert where is nested
        assert nested._count_type.__name__ == "PostCount_leaf"

    async def test_a_filter_field_named_count_keeps_the_name(
        self, orm, models, narrow, run
    ):
        """A schema that already has one goes on calling it."""

        @orm.filter_type(models.Tag)
        class TagFilter:
            name: auto

            @filter_field
            def count(self, value: str, query):
                return narrow.exclude(query, models.Tag, "name", value)

        @orm.type(models.Tag, name="CTag", filters=TagFilter)
        class TagType:
            id: auto
            name: auto

        @orm.type(models.Post, name="CPost", filters=orm.filter(models.Post))
        class PostType:
            title: auto
            tags: list[TagType]

        @strawberry.type
        class Query:
            posts: list[PostType] = orm.field.auto()

        schema = orm.schema(query=Query)
        assert input_fields(schema, "TagFilter")["count"] == "String"
        result = await run(
            schema,
            '{ posts(filter: { object: { tags: { count: "python" } } }) { title } }',
        )
        assert result.errors is None, result.errors
        assert sorted(row["title"] for row in result.data["posts"]) == [GUIDE, RUST]


class AbstractTestRelationCountRepeatedLinks:
    """A row linked to its parent twice is one related row.

    Backends supply ``clubs(query)``, the awaitable result of running *query*
    on :func:`make_club_schema`'s schema, over a club whose one member is
    linked twice.
    """

    async def test_a_row_linked_twice_counts_once(self, clubs):
        query = (
            "{ clubs(filter: { object: { members: { count: { exact: %d } } } }) "
            "{ name } }"
        )
        for number, found in ((1, [{"name": "Chess"}]), (2, [])):
            result = await clubs(query % number)
            assert result.errors is None, result.errors
            assert result.data == {"clubs": found}


def make_club_schema(orm, Person, Club):
    @orm.type(Person, name="CPerson", filters=orm.filter(Person))
    class PersonType:
        id: auto
        name: auto

    @orm.type(Club, name="CClub", filters=orm.filter(Club))
    class ClubType:
        id: auto
        name: auto
        members: list[PersonType]

    @strawberry.type
    class Query:
        clubs: list[ClubType] = orm.field.auto()

    return orm.schema(query=Query)


def make_org_schema(orm, Org, Member):
    @orm.type(Member, name="CMember", filters=orm.filter(Member))
    class MemberType:
        id: auto
        name: auto

    @orm.type(Org, name="COrg", filters=orm.filter(Org))
    class OrgType:
        id: auto
        name: auto
        members: list[MemberType]

    @strawberry.type
    class Query:
        orgs: list[OrgType] = orm.field.auto()

    return orm.schema(query=Query)


KEYLESS_ORG = {"id": 4, "code": None, "name": "Keyless"}

#: Counts of an org's members, and the orgs each keeps once ``KEYLESS_ORG`` is
#: added to those of ``test_to_field_keys.py``, which have a member each.
ORG_COUNTS = [
    (query % count, {"orgs": [{"name": name} for name in names]})
    for count, matching, others in (
        ("{ exact: 1 }", ["Public", "SecretOrg", "Other"], ["Keyless"]),
        ("{ lte: 0 }", ["Keyless"], ["Public", "SecretOrg", "Other"]),
        (
            '{ where: { field: { name: { exact: "Carol" } } }, gte: 1 }',
            ["Other"],
            ["Public", "SecretOrg", "Keyless"],
        ),
    )
    for query, names in (
        ("{ orgs(filter: { object: { members: { count: %s } } }) { name } }", matching),
        (
            "{ orgs(filter: { not: { object: { members: { count: %s } } } }) { name } }",
            others,
        ),
    )
]
