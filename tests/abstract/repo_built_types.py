"""A type built from a repo reads the rows the repo lets a write find.

``orm.type(PostRepo)``, or ``orm.type(Post, repo=PostRepo)``, makes the repo's
``scope_query`` the type's ``scope_rows`` and registers the repo for the
model's writes, so there is one scope for a model's rows wherever they are
read or written. These cases check that the two sides allow the same rows,
and that a second scope cannot be set beside the repo's.

Each backend supplies a ``writes`` fixture: a
:class:`~tests.abstract.write_path_authorization.WriteDb` over its blog
models, in every mode it writes in.
"""

from contextlib import suppress
from typing import Any

import pytest
import strawberry

from strawberry_orm import (
    AbstractRepo,
    MutationPolicy,
    UpsertNotFoundError,
    UpsertValidationError,
)
from strawberry_orm.types import auto
from tests.abstract.repo_scope_shapes import SHAPES
from tests.abstract.write_path_authorization import (
    Blog,
    allow,
    member,
    scoped_repo,
)

#: The posts the repo in each case lets a caller see: Hello and not Other.
VISIBLE = [1]
TITLES = {1: "Hello", 2: "Other"}


def bound_repo(writes: Any, visible: list[int]) -> type:
    """A repo bound to ``Post`` by its generic parameter, showing *visible*."""

    class PostRepo(AbstractRepo[writes.m.Post]):  # type: ignore[name-defined]
        def scope_query(self, query, info):
            return writes.only(query, writes.m.Post, visible)

    return PostRepo


def build(orm: Any, writes: Any, form: str, repo: type) -> type:
    """A type over ``Post`` built from *repo* in *form*."""
    decorate = (
        orm.type(repo, name="ScopedPost")
        if form == "bound"
        else orm.type(writes.m.Post, repo=repo, name="ScopedPost")
    )

    @decorate
    class ScopedPost:
        id: auto
        title: auto

    return ScopedPost


def schema_over(orm: Any, writes: Any, post_type: type) -> Any:
    @orm.type(writes.m.User, name="Writer")
    class Writer:
        id: auto
        name: auto
        posts: list[post_type]  # type: ignore[valid-type]

    @strawberry.type
    class Query:
        posts: list[post_type] = orm.field.eager()  # type: ignore[valid-type]
        users: list[Writer] = orm.field.eager()

    return orm.schema(query=Query)


async def read_titles(writes: Any, schema: Any) -> dict[str, set[str]]:
    """The post titles a caller reads at the root and through each author."""
    result = await writes.execute(
        schema, "{ posts { title } users { posts { title } } }"
    )
    assert result.errors is None, result.errors
    return {
        "root": {post["title"] for post in result.data["posts"]},
        "relation": {
            post["title"] for user in result.data["users"] for post in user["posts"]
        },
    }


async def written_titles(writes: Any, orm: Any) -> set[str]:
    """The post titles an upsert matching each one by title could change."""
    upsert = orm.mutations.upsert_node_input(
        model=writes.m.Post,
        project={
            "_meta": {
                "update": ["title"],
                "upsert": {"where": ["title"], "onMatch": "UPDATE"},
            }
        },
        name="ScopedPostUpsert",
    )
    for title in TITLES.values():
        with suppress(UpsertNotFoundError, UpsertValidationError):
            await writes.upsert(
                orm,
                upsert(
                    where=member(upsert, "where")(title=title),
                    update=member(upsert, "update")(title=f"{title}!"),
                ),
                authorize=allow,
            )
    return {
        post.title.removesuffix("!")
        for post in await writes.rows(writes.m.Post)
        if post.title.endswith("!")
    }


class AbstractTestRepoBuiltTypes(Blog):
    @pytest.mark.parametrize("form", ["bound", "repo="])
    async def test_a_caller_reads_the_rows_a_write_can_find(self, writes, blog, form):
        repo = (
            bound_repo(writes, VISIBLE)
            if form == "bound"
            else scoped_repo(writes, VISIBLE)
        )
        orm = writes.new_orm()
        schema = schema_over(orm, writes, build(orm, writes, form, repo))

        read = await read_titles(writes, schema)
        written = await written_titles(writes, orm)

        assert read == {"root": {"Hello"}, "relation": {"Hello"}}
        assert written == {"Hello"}

    async def test_the_repo_is_registered_for_writes(self, writes, blog):
        tags = {writes.m.Tag: AbstractRepo}
        orm = writes.new_orm(repos=tags)
        repo = bound_repo(writes, VISIBLE)
        build(orm, writes, "bound", repo)

        assert type(orm.backend.get_repo(writes.m.Post)) is repo
        assert tags == {writes.m.Tag: AbstractRepo}, "the app's dict was changed"

    async def test_the_same_repo_in_repos_is_kept(self, writes, blog):
        repo = bound_repo(writes, VISIBLE)
        orm = writes.new_orm(repos={writes.m.Post: repo})
        schema = schema_over(orm, writes, build(orm, writes, "bound", repo))

        assert (await read_titles(writes, schema))["root"] == {"Hello"}
        assert await written_titles(writes, orm) == {"Hello"}

    async def test_a_different_repo_in_repos_is_refused(self, writes, blog):
        orm = writes.new_orm(repos={writes.m.Post: scoped_repo(writes, [1, 2])})
        with pytest.raises(ValueError, match="read under one scope and written"):
            build(orm, writes, "bound", bound_repo(writes, VISIBLE))

    @pytest.mark.filterwarnings("ignore:MutationPolicy is deprecated")
    async def test_a_policy_is_refused(self, writes, blog):
        orm = writes.new_orm(policy=MutationPolicy())
        with pytest.raises(ValueError, match="created with policy="):
            build(orm, writes, "bound", bound_repo(writes, VISIBLE))

    async def test_two_types_from_one_repo(self, writes, blog):
        orm = writes.new_orm()
        repo = bound_repo(writes, VISIBLE)

        @orm.type(repo, name="ListedPost")
        class ListedPost:
            id: auto
            title: auto

        @orm.type(repo, name="DetailedPost")
        class DetailedPost:
            id: auto
            title: auto
            body: auto

        @strawberry.type
        class Query:
            listed: list[ListedPost] = orm.field.eager()
            detailed: list[DetailedPost] = orm.field.eager()

        result = await writes.execute(
            orm.schema(query=Query), "{ listed { title } detailed { title } }"
        )
        assert result.errors is None, result.errors
        assert result.data == {
            "listed": [{"title": "Hello"}],
            "detailed": [{"title": "Hello"}],
        }

    @pytest.mark.parametrize("repo_first", [True, False])
    async def test_another_types_scope_over_the_model_is_refused(
        self, writes, blog, repo_first
    ):
        orm = writes.new_orm()
        m = writes.m

        def own_scope() -> None:
            @orm.type(m.Post, name="OwnScopePost")
            class OwnScopePost:
                id: auto

                @classmethod
                def scope_rows(cls, query, info):
                    return query

        def from_repo() -> None:
            build(orm, writes, "bound", bound_repo(writes, VISIBLE))

        first, second = (from_repo, own_scope) if repo_first else (own_scope, from_repo)
        first()
        with pytest.raises(ValueError, match="both define scope_rows"):
            second()

    @pytest.mark.parametrize("hook", ["scope_rows", "get_queryset"])
    async def test_a_scope_of_the_class_beside_the_repo_is_refused(
        self, writes, blog, hook
    ):
        orm = writes.new_orm()

        class Base:
            pass

        setattr(Base, hook, classmethod(lambda cls, query, info: query))
        with pytest.raises(ValueError, match=f"also has {hook}"):

            @orm.type(bound_repo(writes, VISIBLE))
            class Scoped(Base):
                id: auto

        assert orm.backend.get_repo(writes.m.Post) is None

    async def test_an_async_scope_query_is_refused(self, writes, blog):
        class AsyncRepo(AbstractRepo[writes.m.Post]):  # type: ignore[name-defined]
            async def scope_query(self, query, info):
                return query

        orm = writes.new_orm()
        with pytest.raises(TypeError, match="scope_query is async"):
            orm.type(AsyncRepo)

    async def test_a_repo_keeping_the_default_scope_adds_none(self, writes, blog):
        class OpenRepo(AbstractRepo[writes.m.Post]):  # type: ignore[name-defined]
            def can_create(self, data, info):
                return False

        orm = writes.new_orm()
        orm.backend._warn_missing_scope = True
        with pytest.warns(UserWarning, match="built from OpenRepo, which keeps"):
            post_type = build(orm, writes, "bound", OpenRepo)
        orm.backend._warn_missing_scope = False

        assert writes.m.Post not in orm.backend._type_querysets
        assert not hasattr(post_type, "scope_rows")
        assert type(orm.backend.get_repo(writes.m.Post)) is OpenRepo
        read = await read_titles(writes, schema_over(orm, writes, post_type))
        assert read["root"] == {"Hello", "Other"}

    @pytest.mark.parametrize("shape", list(SHAPES))
    async def test_a_read_allows_what_a_write_would(self, writes, blog, shape):
        class Shaped(AbstractRepo[writes.m.Post]):  # type: ignore[name-defined]
            def scope_query(self, query, info):
                return SHAPES[shape](query)

        orm = writes.new_orm()
        schema = schema_over(orm, writes, build(orm, writes, "bound", Shaped))
        result = await writes.execute(schema, "{ posts { title } }")

        if shape == "limit to none":
            assert result.errors is None, result.errors
            assert result.data == {"posts": []}
        else:
            assert result.errors, "a scope that limits or offsets was applied"
            assert "cannot limit or offset" in result.errors[0].message

    async def test_the_type_sets_the_model_of_a_repo_bound_to_none(self, writes, blog):
        seen = []

        class Unbound(AbstractRepo):
            def scope_query(self, query, info):
                seen.append(self.model)
                return writes.only(query, self.model, VISIBLE)

        orm = writes.new_orm()
        schema = schema_over(orm, writes, build(orm, writes, "repo=", Unbound))
        assert (await read_titles(writes, schema))["root"] == {"Hello"}
        assert seen and set(seen) == {writes.m.Post}

    async def test_the_type_takes_the_repos_scope_as_a_classmethod(self, writes, blog):
        repo = bound_repo(writes, VISIBLE)
        orm = writes.new_orm()
        post_type = build(orm, writes, "bound", repo)
        other = writes.new_orm()
        again = build(other, writes, "bound", repo)

        assert post_type.scope_rows.__func__ is orm.backend.repo_scope(
            repo, writes.m.Post
        )
        assert post_type.__orm_repo__ is repo
        assert again.scope_rows.__func__ is not post_type.scope_rows.__func__

    async def test_what_cannot_build_a_type(self, writes, blog):
        orm = writes.new_orm()
        m = writes.m
        bound = bound_repo(writes, VISIBLE)
        with pytest.raises(TypeError, match="is bound to no model"):
            orm.type(scoped_repo(writes, VISIBLE))
        with pytest.raises(TypeError, match="was given two repos"):
            orm.type(bound, repo=bound)
        with pytest.raises(TypeError, match="repo= takes an AbstractRepo subclass"):
            orm.type(m.Post, repo=object)
        with pytest.raises(TypeError, match="so it cannot scope a type over"):
            orm.type(m.User, repo=bound)
