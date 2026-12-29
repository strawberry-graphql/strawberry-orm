"""``not:`` around ``inList`` and ``notInList``, however many deep.

Backends supply ``orm``, ``models`` and ``run`` as for
``filter_to_one_presence``, whose seed this reads: "Nice post!" is comment 1,
"Thanks!" 2 and "Great guide" 3.
"""

import pytest
import strawberry

from strawberry_orm.types import auto

NICE, THANKS, GUIDE = "Nice post!", "Thanks!", "Great guide"

IN = '{ field: { body: { inList: ["Thanks!"] } } }'
NOT_IN = '{ field: { body: { notInList: ["Thanks!"] } } }'


def _not(filter_):
    return f"{{ not: {filter_} }}"


class AbstractTestNegatedLists:
    @pytest.mark.parametrize(
        ("filter_", "kept"),
        [
            (IN, [THANKS]),
            (NOT_IN, [NICE, GUIDE]),
            (_not(IN), [NICE, GUIDE]),
            (_not(NOT_IN), [THANKS]),
            (_not("{ field: { id: { notInList: [1, 2] } } }"), [NICE, THANKS]),
            (_not(_not(IN)), [THANKS]),
            (_not(_not(NOT_IN)), [NICE, GUIDE]),
            (_not(_not(_not(NOT_IN))), [THANKS]),
            (_not(f"{{ all: [{_not(IN)}] }}"), [THANKS]),
            (
                _not(f"{{ all: [{NOT_IN}, {{ field: {{ id: {{ lt: 3 }} }} }}] }}"),
                [THANKS, GUIDE],
            ),
            (
                _not(f"{{ any: [{NOT_IN}, {{ field: {{ id: {{ exact: 1 }} }} }}] }}"),
                [THANKS],
            ),
        ],
    )
    async def test_each_not_reverses_what_it_is_around(
        self, orm, models, run, filter_, kept
    ):
        @orm.type(models.Comment, filters=orm.filter(models.Comment))
        class CommentType:
            id: auto
            body: auto

        @strawberry.type
        class Query:
            comments: list[CommentType] = orm.field.auto()

        schema = orm.schema(query=Query)
        result = await run(schema, f"{{ comments(filter: {filter_}) {{ body }} }}")
        assert result.errors is None
        assert [row["body"] for row in result.data["comments"]] == kept
