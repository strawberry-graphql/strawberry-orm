"""A to-one relation into a scoped type: a hidden related row reads as none.

A filter through the relation must answer the same for a row whose related row
the caller cannot read as for a row with no related row at all - asked
directly, through ``isNull``, or under ``not:`` - or the answer tells the two
apart.

Backends supply:

``orm``                             a fresh ORM
``models``                          ``Comment``
``run(schema, query, variables)``   awaitable result of running *query*
``narrow``                          ``exclude``, ``(query, model, field, value)``
                                    returning *query* without the rows where
                                    *field* is *value*

The seed: Bob wrote "Nice post!", Alice "Thanks!" in reply to it, and Charlie
"Great guide", which replies to nothing.
"""

import pytest
import strawberry

from strawberry_orm.types import auto

BOB, CHARLIE = 2, 3

PARENT = "{ comments(filter: { object: { parent: %s } }) { body } }"
NOT_PARENT = "{ comments(filter: { not: { object: { parent: %s } } }) { body } }"


def _schema(orm, models, narrow=None, hidden_author=None):
    """Comments, a reply's parent among them, by every author but one.

    Without *narrow* the parent's type has no row scope at all.
    """
    Comment = models.Comment

    class ParentType:
        id: auto
        body: auto

        if narrow is not None:

            @classmethod
            def scope_rows(cls, query, info):
                return narrow.exclude(query, Comment, "author_id", hidden_author)

    # A filter goes on through a parent only to what it shows. Set here, as
    # types local to a function cannot be named in a string.
    ParentType.__annotations__["parent"] = ParentType | None
    orm.type(Comment, name="ParentComment", filters=orm.filter(Comment))(ParentType)

    @orm.type(Comment, name="ReplyComment", filters=orm.filter(Comment))
    class ReplyType:
        id: auto
        body: auto
        parent: ParentType | None

    @strawberry.type
    class Query:
        comments: list[ReplyType] = orm.field.auto()

    return orm.schema(query=Query)


def bodies(*names):
    return {"comments": [{"body": name} for name in names]}


class AbstractTestToOnePresenceIntoAScopedType:
    """Bob is hidden: "Thanks!" replies to a row the caller cannot read."""

    async def test_a_hidden_parent_is_null(self, orm, models, narrow, run):
        schema = _schema(orm, models, narrow, BOB)
        result = await run(schema, PARENT % "{ isNull: true }")
        assert result.data == bodies("Thanks!", "Great guide")

    async def test_a_hidden_parent_is_not_present(self, orm, models, narrow, run):
        schema = _schema(orm, models, narrow, BOB)
        result = await run(schema, PARENT % "{ isNull: false }")
        assert result.data == bodies()

    async def test_not_present_matches_a_hidden_parent(self, orm, models, narrow, run):
        schema = _schema(orm, models, narrow, BOB)
        result = await run(schema, NOT_PARENT % "{ isNull: false }")
        assert result.data == bodies("Thanks!", "Great guide")

    async def test_not_null_skips_a_hidden_parent(self, orm, models, narrow, run):
        schema = _schema(orm, models, narrow, BOB)
        result = await run(schema, NOT_PARENT % "{ isNull: true }")
        assert result.data == bodies()

    async def test_a_hidden_parent_is_not_matched(self, orm, models, narrow, run):
        schema = _schema(orm, models, narrow, BOB)
        result = await run(
            schema, PARENT % '{ field: { body: { startsWith: "Nice" } } }'
        )
        assert result.data == bodies()

    async def test_not_a_match_answers_alike_for_a_hidden_or_no_parent(
        self, orm, models, narrow, run
    ):
        schema = _schema(orm, models, narrow, BOB)
        hidden = await run(
            schema, NOT_PARENT % '{ field: { body: { startsWith: "Nice" } } }'
        )
        absent = await run(
            schema, NOT_PARENT % '{ field: { body: { startsWith: "zzz" } } }'
        )
        assert hidden.data == absent.data == bodies("Thanks!", "Great guide")

    async def test_not_the_hidden_parents_key_matches_it(
        self, orm, models, narrow, run
    ):
        schema = _schema(orm, models, narrow, BOB)
        result = await run(schema, NOT_PARENT % "{ field: { id: { exact: 1 } } }")
        assert result.data == bodies("Thanks!", "Great guide")


class AbstractTestToOnePresenceOfAReadableRow:
    """Charlie is hidden: "Thanks!" replies to a row the caller can read."""

    async def test_no_parent_is_null(self, orm, models, narrow, run):
        schema = _schema(orm, models, narrow, CHARLIE)
        result = await run(schema, PARENT % "{ isNull: true }")
        assert result.data == bodies("Nice post!")

    async def test_a_readable_parent_is_present(self, orm, models, narrow, run):
        schema = _schema(orm, models, narrow, CHARLIE)
        result = await run(schema, PARENT % "{ isNull: false }")
        assert result.data == bodies("Thanks!")

    async def test_not_present_skips_a_readable_parent(self, orm, models, narrow, run):
        schema = _schema(orm, models, narrow, CHARLIE)
        result = await run(schema, NOT_PARENT % "{ isNull: false }")
        assert result.data == bodies("Nice post!")

    async def test_a_readable_parent_is_matched(self, orm, models, narrow, run):
        schema = _schema(orm, models, narrow, CHARLIE)
        result = await run(
            schema, PARENT % '{ field: { body: { startsWith: "Nice" } } }'
        )
        assert result.data == bodies("Thanks!")

    async def test_not_a_match_skips_a_readable_match(self, orm, models, narrow, run):
        schema = _schema(orm, models, narrow, CHARLIE)
        result = await run(
            schema, NOT_PARENT % '{ field: { body: { startsWith: "Nice" } } }'
        )
        assert result.data == bodies("Nice post!")

    async def test_a_second_hop_through_the_relation_is_applied(
        self, orm, models, narrow, run
    ):
        """However deep, each hop takes the whole filter, ``object`` included.

        No comment here has a grandparent, let alone a great-grandparent; a
        hop left without ``object`` would match every comment with a parent.
        """
        schema = _schema(orm, models, narrow, CHARLIE)
        hop = "{ object: { parent: %s } }"
        for depth in (1, 2):
            deepest = "{ isNull: false }"
            for _ in range(depth):
                deepest = hop % deepest
            result = await run(schema, PARENT % deepest)
            assert result.data == bodies()
        result = await run(schema, PARENT % (hop % "{ isNull: true }"))
        assert result.data == bodies("Thanks!")


NICE, THANKS, GUIDE = "Nice post!", "Thanks!", "Great guide"
GRANDPARENT = "{ object: { parent: %s } }"


class AbstractTestNotThroughAnUnscopedToOne:
    """Every parent is readable: "Thanks!" replies to "Nice post!", id 1.

    A row with no parent matches nothing asked of one, so ``not`` keeps it.
    """

    @pytest.fixture
    def schema(self, orm, models):
        return _schema(orm, models)

    @pytest.mark.parametrize(
        ("parent", "kept"),
        [
            ("{ field: { id: { exact: 1 } } }", [NICE, GUIDE]),
            ("{ field: { id: { exact: 9 } } }", [NICE, THANKS, GUIDE]),
            ("{ field: { id: { inList: [1] } } }", [NICE, GUIDE]),
            ('{ field: { body: { exact: "Nice post!" } } }', [NICE, GUIDE]),
            ('{ field: { body: { exact: "zzz" } } }', [NICE, THANKS, GUIDE]),
            (GRANDPARENT % "{ field: { id: { exact: 1 } } }", [NICE, THANKS, GUIDE]),
            (
                GRANDPARENT % '{ field: { body: { exact: "zzz" } } }',
                [NICE, THANKS, GUIDE],
            ),
            # The key itself can be asked whether it is null.
            ("{ field: { id: { isNull: true } } }", [THANKS]),
            ("{ field: { id: { isNull: false } } }", [NICE, GUIDE]),
            ("{ field: { id: { isNull: false, exact: 1 } } }", [NICE, GUIDE]),
            (
                "{ any: [{ field: { id: { isNull: true } } },"
                " { field: { id: { exact: 1 } } }] }",
                [],
            ),
            (
                "{ any: [{ field: { id: { isNull: false } } },"
                " { field: { id: { exact: 1 } } }] }",
                [NICE, GUIDE],
            ),
            (
                "{ all: [{ field: { id: { isNull: true } } },"
                " { field: { id: { exact: 1 } } }] }",
                [NICE, THANKS, GUIDE],
            ),
        ],
    )
    async def test_not_keeps_a_row_with_no_parent(self, schema, run, parent, kept):
        result = await run(schema, NOT_PARENT % parent)
        assert result.errors is None
        assert result.data == bodies(*kept)

    async def test_not_around_several_conditions(self, schema, run):
        result = await run(
            schema,
            "{ comments(filter: { not: { any: ["
            " { object: { parent: { field: { id: { exact: 1 } } } } },"
            ' { field: { body: { exact: "Great guide" } } }'
            " ] } }) { body } }",
        )
        assert result.data == bodies(NICE)

    @pytest.mark.parametrize(
        ("parent", "kept"),
        [
            ("{ field: { id: { exact: 1 } } }", [THANKS]),
            ("{ field: { id: { isNull: true } } }", [NICE, GUIDE]),
            ("{ field: { id: { isNull: false } } }", [THANKS]),
            ("{ not: { field: { id: { isNull: false } } } }", [NICE, GUIDE]),
            ("{ isNull: true }", [NICE, GUIDE]),
            ("{ isNull: false }", [THANKS]),
        ],
    )
    async def test_what_is_asked_of_a_parent_is_unchanged(
        self, schema, run, parent, kept
    ):
        result = await run(schema, PARENT % parent)
        assert result.data == bodies(*kept)


class AbstractTestAHopNeedsARelatedRow:
    """What is asked past a hop is asked of a related row, so one has to exist.

    Not on Django, whose own lookups read a missing row's columns as null.
    """

    @pytest.fixture
    def schema(self, orm, models):
        return _schema(orm, models)

    @pytest.mark.parametrize(
        ("parent", "kept"),
        [
            ("{ field: { id: { neq: 9 } } }", [THANKS]),
            ("{ field: { id: { notInList: [9] } } }", [THANKS]),
            ("{ not: { field: { id: { exact: 9 } } } }", [THANKS]),
            ('{ not: { field: { body: { exact: "zzz" } } } }', [THANKS]),
            ("{ field: { body: { isNull: true } } }", []),
            (GRANDPARENT % "{ isNull: true }", [THANKS]),
            (
                "{ not: %s }" % (GRANDPARENT % "{ field: { id: { exact: 1 } } }"),
                [THANKS],
            ),
        ],
    )
    async def test_a_row_with_no_parent_is_a_miss(self, schema, run, parent, kept):
        result = await run(schema, PARENT % parent)
        assert result.data == bodies(*kept)
        rest = await run(schema, NOT_PARENT % parent)
        assert rest.data == bodies(
            *(body for body in (NICE, THANKS, GUIDE) if body not in kept)
        )
