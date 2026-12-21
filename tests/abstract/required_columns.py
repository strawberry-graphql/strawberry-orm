"""Create inputs require the columns a new row cannot be without.

A column that takes no ``NULL`` and that nothing fills in is non-null in
``orm.input()`` and in a node input's ``create``. One the model or the database
fills in may be left out, and so may every column of an update.

Backends supply ``orm``, a ``Ticket`` with the columns below, and ``insert``,
which writes a row with the given values and raises if the database refuses it.

========== ===============================
title      neither nullable nor filled in
seats      neither nullable nor filled in
desk_id    neither nullable nor filled in
note       nullable
status     the model has a default
priority   the database has a default
opened_at  the model stamps it
========== ===============================
"""

from typing import Any

import pytest
import strawberry

from strawberry_orm.types import auto
from tests.abstract.mutation_node_input_relations import _schema, errors, shape

OPTIONAL = {
    "title": "String",
    "seats": "Int",
    "note": "String",
    "status": "String",
    "priority": "Int",
    "openedAt": "DateTime",
}
REQUIRED = {**OPTIONAL, "title": "String!", "seats": "Int!"}


def _upsert(orm: Any, ticket: type, where: Any) -> strawberry.Schema:
    return _schema(
        save=orm.mutations.upsert_node_input(
            model=ticket,
            project={
                "_meta": {
                    "name": "Ticket",
                    "create": True,
                    "update": True,
                    "upsert": {"where": where},
                }
            },
            name="SaveTicket",
        )
    )


class AbstractTestRequiredColumns:
    def test_an_input_requires_them(self, orm, Ticket):
        schema = _schema(create=orm.input(Ticket))
        assert shape(schema, "TicketInput") == REQUIRED

    def test_an_input_naming_a_foreign_key_requires_it(self, orm, Ticket):
        schema = _schema(create=orm.input(Ticket, include=["title", "desk_id"]))
        assert shape(schema, "TicketInput") == {"title": "String!", "deskId": "Int!"}

    def test_a_partial_requires_nothing(self, orm, Ticket):
        schema = _schema(patch=orm.partial(Ticket))
        assert shape(schema, "TicketPartialInput") == OPTIONAL

    def test_a_node_input_requires_them_to_create_but_not_to_update(self, orm, Ticket):
        project = {"ticket": {"_meta": {"name": "Ticket"}}}
        schema = _schema(
            create=orm.mutations.create_node_input(models=[Ticket], project=project),
            update=orm.mutations.update_node_input(models=[Ticket], project=project),
        )
        assert shape(schema, "TicketCreate") == REQUIRED
        assert shape(schema, "TicketUpdate") == {**OPTIONAL, "id": "ID!"}

    def test_an_upsert_does_not_ask_again_for_what_it_matched_on(self, orm, Ticket):
        """A row created on a miss takes the values ``where`` was sent."""
        schema = _upsert(orm, Ticket, ["title"])
        assert shape(schema, "TicketWhere") == {"title": "String!"}
        assert shape(schema, "TicketCreate") == {**REQUIRED, "title": "String"}
        assert shape(schema, "TicketPatch") == OPTIONAL

    def test_an_upsert_matching_on_any_column_still_asks_for_them(self, orm, Ticket):
        """An optional ``where`` may leave a column out, so it seeds nothing."""
        assert shape(_upsert(orm, Ticket, True), "TicketCreate") == REQUIRED

    def test_a_request_without_one_is_refused(self, orm, Ticket):
        schema = _schema(create=orm.input(Ticket))
        assert errors(schema, 'mutation { create(input: {title: "Leak"}) }') == [
            "Expected value of type 'TicketInput' to include required field "
            "'seats', found: { title: \"Leak\" }."
        ]
        sent = schema.execute_sync(
            'mutation { create(input: {title: "Leak", seats: 2}) }'
        )
        assert sent.errors is None
        assert sent.data == {"create": True}

    def test_auto_shows_them_non_null(self, orm, Ticket):
        """A read never finds ``NULL`` in a column that takes none, filled in or
        not."""

        @orm.type(Ticket)
        class TicketType:
            title: auto
            seats: auto
            desk_id: auto
            note: auto
            status: auto
            priority: auto
            opened_at: auto

        @strawberry.type
        class Query:
            tickets: list[TicketType] = orm.field.eager()

        assert shape(orm.schema(query=Query), "TicketType") == {
            "title": "String!",
            "seats": "Int!",
            "deskId": "Int!",
            "note": "String",
            "status": "String!",
            "priority": "Int!",
            "openedAt": "DateTime!",
        }

    async def test_the_database_takes_a_row_with_only_them(self, insert):
        await insert(title="Leak", seats=2, desk_id=1)

    @pytest.mark.parametrize("missing", ["seats", "desk_id"])
    async def test_the_database_refuses_a_row_without_one(self, insert, missing):
        values = {"title": "Leak", "seats": 2, "desk_id": 1}
        del values[missing]
        with pytest.raises(Exception, match=f"(?i)null.*{missing}|{missing}.*null"):
            await insert(**values)
