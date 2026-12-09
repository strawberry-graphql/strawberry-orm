"""A to-many relation or root field annotated as a nullable list is a list.

``posts: list[PostType] | None`` and ``Optional[list[PostType]]`` were taken for
to-one relations, since only a bare ``list[T]`` was recognised: rows a resolver
returned came back as one row in a list's place ("Expected Iterable"), and the
relation took no ``filter`` or ``order`` arguments. At the root, the same
spellings took no arguments either, and without a resolver the schema was
refused as naming no ``@orm.type``.

A backend provides ``orm`` and ``models`` (``User``, ``Post``), and on the test
class:

- ``run(schema, query)``, executing against the seeded rows;
- ``published_only(qs)``, keeping the published posts;
- ``load_users()``, every user, read before any execution, in id order.

Seed: Alice wrote "Hello World" and "GraphQL Guide", Bob only the draft, and
Charlie "Rust Adventures".
"""

from typing import Optional

import pytest
import strawberry

from strawberry_orm import auto

SPELLINGS = {
    "union": lambda post_type: list[post_type] | None,
    "optional": lambda post_type: Optional[list[post_type]],  # noqa: UP045
}


class AbstractTestQueryOptionalListRelations:
    async def execute(self, schema, query):
        result = await self.run(schema, query)
        assert result.errors is None, result.errors
        return result.data

    def post_type(self, orm, models):
        published_only = self.published_only

        @orm.type(
            models.Post, filters=orm.filter(models.Post), order=orm.order(models.Post)
        )
        class PostType:
            id: auto
            title: auto

            @classmethod
            def scope_rows(cls, qs, info):
                return published_only(qs)

        return PostType

    def user_type(self, orm, models, spelling):
        namespace = {
            "__annotations__": {
                "id": auto,
                "name": auto,
                "posts": SPELLINGS[spelling](self.post_type(orm, models)),
            }
        }
        return orm.type(models.User)(type("UserType", (), namespace))

    @pytest.mark.parametrize("optimizer", [True, False])
    @pytest.mark.parametrize("spelling", sorted(SPELLINGS))
    async def test_rows_a_resolver_returned_list_their_relation(
        self, orm, models, spelling, optimizer
    ):
        UserType = self.user_type(orm, models, spelling)
        users = await self.load_users()

        @strawberry.type
        class Query:
            @strawberry.field
            def users(self, info: strawberry.Info) -> list[UserType]:
                return users

        schema = orm.schema(query=Query, optimizer=optimizer)
        data = await self.execute(schema, "{ users { name posts { title } } }")
        assert data == {
            "users": [
                {
                    "name": "Alice",
                    "posts": [{"title": "Hello World"}, {"title": "GraphQL Guide"}],
                },
                {"name": "Bob", "posts": []},
                {"name": "Charlie", "posts": [{"title": "Rust Adventures"}]},
            ]
        }

    @pytest.mark.parametrize("spelling", sorted(SPELLINGS))
    async def test_the_relation_takes_the_list_arguments(self, orm, models, spelling):
        UserType = self.user_type(orm, models, spelling)
        users = await self.load_users()

        @strawberry.type
        class Query:
            @strawberry.field
            def users(self, info: strawberry.Info) -> list[UserType]:
                return users

        schema = orm.schema(query=Query)
        data = await self.execute(
            schema,
            '{ users { name posts(filter: {field: {title: {startsWith: "G"}}})'
            " { title } } }",
        )
        assert data == {
            "users": [
                {"name": "Alice", "posts": [{"title": "GraphQL Guide"}]},
                {"name": "Bob", "posts": []},
                {"name": "Charlie", "posts": []},
            ]
        }

    #: Filtered and ordered, so a root field shows it took both arguments.
    ARGUMENTS = (
        '{ posts(filter: {field: {title: {contains: "u"}}},'
        " order: [{field: {title: DESC}}]) { title } }"
    )
    #: Published titles with a "u" in them, in descending title order.
    ARGUED = {"posts": [{"title": "Rust Adventures"}, {"title": "GraphQL Guide"}]}

    @pytest.mark.parametrize("spelling", sorted(SPELLINGS))
    async def test_a_root_field_without_a_resolver_lists_the_rows(
        self, orm, models, spelling
    ):
        """The library builds it, where the schema was refused as naming no type."""
        namespace = {
            "__annotations__": {
                "posts": SPELLINGS[spelling](self.post_type(orm, models))
            },
            "posts": orm.field.eager(),
        }
        schema = orm.schema(query=strawberry.type(type("Query", (), namespace)))
        assert await self.execute(schema, self.ARGUMENTS) == self.ARGUED
        assert await self.execute(
            schema, "{ posts(order: [{field: {title: ASC}}]) { title } }"
        ) == {
            "posts": [
                {"title": "GraphQL Guide"},
                {"title": "Hello World"},
                {"title": "Rust Adventures"},
            ]
        }

    @pytest.mark.parametrize("spelling", sorted(SPELLINGS))
    async def test_a_root_resolver_takes_the_list_arguments(
        self, orm, models, spelling
    ):
        def posts(info: strawberry.Info, none: bool = False):
            if none:
                return None
            return orm.backend.get_default_queryset(models.Post, limited=False)

        posts.__annotations__["return"] = SPELLINGS[spelling](
            self.post_type(orm, models)
        )
        namespace = {"posts": orm.field.eager()(posts)}
        schema = orm.schema(query=strawberry.type(type("Query", (), namespace)))
        assert await self.execute(schema, self.ARGUMENTS) == self.ARGUED
        assert await self.execute(
            schema,
            '{ posts(none: true, filter: {field: {title: {contains: "u"}}}) { title } }',
        ) == {"posts": None}
