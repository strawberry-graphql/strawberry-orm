"""A to-one relation whose foreign key is ``NULL`` reads as none, unasked.

No row can match a ``NULL`` key, so the related type's scope has nothing to
narrow. SQLAlchemy built and ran a statement comparing the key with ``NULL``
anyway, once for each such row, and warned about it each time.

Backends supply:

``orm``                 a fresh ORM
``models``              ``Comment``
``narrow``              ``exclude``, ``(query, model, field, value)`` returning
                        *query* without the rows where *field* is *value*
``statements``          a context manager yielding the SQL sent while open

and on the test class ``run(schema, query)`` and ``load_comments()``, every
comment, read before any execution, in id order.

The seed: Bob wrote "Nice post!", Alice "Thanks!" in reply to it, and Charlie
"Great guide", which replies to nothing.
"""

import pytest
import strawberry

from strawberry_orm.types import auto

NOBODY = 99


class AbstractTestQueryNullToOneRelations:
    async def execute(self, schema, query):
        result = await self.run(schema, query)
        assert result.errors is None, result.errors
        return result.data

    def schema(self, orm, models, narrow, comments, optimizer):
        Comment = models.Comment

        class ParentType:
            id: auto
            body: auto

            @classmethod
            def scope_rows(cls, query, info):
                return narrow.exclude(query, Comment, "author_id", NOBODY)

        # Set here, as types local to a function cannot be named in a string.
        ParentType.__annotations__["parent"] = ParentType | None
        orm.type(Comment, name="ParentComment")(ParentType)

        @orm.type(Comment, name="ReplyComment")
        class ReplyType:
            id: auto
            body: auto
            parent: ParentType | None

        @strawberry.type
        class Query:
            @strawberry.field
            def comments(self, info: strawberry.Info) -> list[ReplyType]:
                return comments

        return orm.schema(query=Query, optimizer=optimizer)

    @pytest.mark.parametrize("optimizer", [True, False])
    async def test_a_null_key_sends_no_statement(
        self, orm, models, narrow, statements, optimizer
    ):
        comments = [c for c in await self.load_comments() if c.parent_id is None]
        schema = self.schema(orm, models, narrow, comments, optimizer)

        with statements() as without_parent:
            await self.execute(schema, "{ comments { body } }")
        with statements() as with_parent:
            data = await self.execute(schema, "{ comments { body parent { body } } }")

        assert data == {
            "comments": [
                {"body": "Nice post!", "parent": None},
                {"body": "Great guide", "parent": None},
            ]
        }
        assert len(with_parent) == len(without_parent)

    @pytest.mark.parametrize("optimizer", [True, False])
    async def test_a_set_key_still_reads_its_row(self, orm, models, narrow, optimizer):
        comments = await self.load_comments()
        schema = self.schema(orm, models, narrow, comments, optimizer)

        data = await self.execute(schema, "{ comments { body parent { body } } }")

        assert data == {
            "comments": [
                {"body": "Nice post!", "parent": None},
                {"body": "Thanks!", "parent": {"body": "Nice post!"}},
                {"body": "Great guide", "parent": None},
            ]
        }
