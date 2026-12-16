"""The columns a create requires (Tortoise)."""

import pytest
import pytest_asyncio
from tortoise import Tortoise, fields
from tortoise.models import Model

from strawberry_orm import StrawberryORM
from tests.abstract.mutation_node_input_relations import _schema, shape
from tests.abstract.required_columns import AbstractTestRequiredColumns
from tests.backends.tortoise import rq_models as m


@pytest.fixture
def orm():
    return StrawberryORM.for_tortoise(lazy_resolution="off", warn_missing_scope=False)


@pytest_asyncio.fixture
async def Ticket():
    """The model, once ``Tortoise.init`` has wired its foreign key."""
    await Tortoise.init(
        db_url="sqlite://:memory:",
        modules={"models": ["tests.backends.tortoise.rq_models"]},
    )
    yield m.Ticket
    await Tortoise.close_connections()


@pytest_asyncio.fixture
async def insert(Ticket):
    await Tortoise.generate_schemas()
    await m.Desk.create(id=1)
    return Ticket.create


class TestRequiredColumns(AbstractTestRequiredColumns):
    pass


# -- Columns only Tortoise fills in ----------------------------------------------


def test_a_column_something_fills_in_is_not_required(orm):
    assert orm.backend._required_columns(m.Code) == {"value"}


def test_a_key_the_caller_chooses_is_required(orm):
    schema = _schema(
        code=orm.input(m.Code, exclude_pk=False),
        desk=orm.input(m.Desk, exclude_pk=False),
    )
    assert shape(schema, "CodeInput") == {"value": "String!", "usedAt": "DateTime"}
    assert shape(schema, "DeskInput") == {"id": "Int"}


class Unopened(Model):
    """Never initialized, so ``desk`` has no column of its own yet."""

    id = fields.IntField(primary_key=True)
    desk = fields.ForeignKeyField(m.Desk, related_name="unopened")
    spare = fields.ForeignKeyField(m.Desk, related_name="spares", null=True)


def test_a_foreign_key_is_required_before_init_too(orm):
    schema = _schema(create=orm.input(Unopened, include=["desk_id", "spare_id"]))
    assert "desk_id" not in Unopened._meta.fields_map
    assert shape(schema, "UnopenedInput") == {"deskId": "Int!", "spareId": "Int"}
