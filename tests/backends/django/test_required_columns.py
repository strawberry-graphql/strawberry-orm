"""The columns a create requires (Django)."""

import pytest
from django.db import connection, models

from strawberry_orm import StrawberryORM
from tests.abstract.mutation_node_input_relations import _schema, shape
from tests.abstract.required_columns import AbstractTestRequiredColumns
from tests.backends.django.test_insert_only_upserts import _on_db_thread


class RqDesk(models.Model):
    class Meta:
        app_label = "testapp"
        db_table = "rq_desk"


class RqTicket(models.Model):
    title = models.CharField(max_length=50)
    seats = models.IntegerField()
    note = models.CharField(max_length=50, null=True)
    status = models.CharField(max_length=20, default="open")
    priority = models.IntegerField(db_default=3)
    opened_at = models.DateTimeField(auto_now_add=True)
    desk = models.ForeignKey(RqDesk, on_delete=models.CASCADE, related_name="+")

    class Meta:
        app_label = "testapp"
        db_table = "rq_ticket"


RqTicket.__name__ = "Ticket"


@pytest.fixture
def orm():
    return StrawberryORM.for_django(lazy_resolution="off", warn_missing_scope=False)


@pytest.fixture
def Ticket():
    return RqTicket


@pytest.fixture
def insert(setup_tables):
    existing = connection.introspection.table_names()
    with connection.schema_editor() as editor:
        for model in (RqDesk, RqTicket):
            if model._meta.db_table not in existing:
                editor.create_model(model)
    RqDesk.objects.create(pk=1)

    async def insert(**values):
        await _on_db_thread(lambda: RqTicket.objects.create(**values))

    yield insert
    RqTicket.objects.all().delete()
    RqDesk.objects.all().delete()


class TestRequiredColumns(AbstractTestRequiredColumns):
    pass


# -- Columns only Django fills in ------------------------------------------------


class RqAsset(models.Model):
    name = models.CharField(max_length=50)
    nickname = models.CharField(max_length=50, blank=True)
    slug = models.SlugField(editable=False)
    length = models.IntegerField()
    doubled = models.GeneratedField(
        expression=models.F("length") * 2,
        output_field=models.IntegerField(),
        db_persist=True,
    )

    class Meta:
        app_label = "testapp"
        db_table = "rq_asset"


class RqVehicle(RqAsset):
    plate = models.CharField(max_length=10)

    class Meta:
        app_label = "testapp"
        db_table = "rq_vehicle"


class RqCode(models.Model):
    value = models.CharField(max_length=10, primary_key=True)

    class Meta:
        app_label = "testapp"
        db_table = "rq_code"


@pytest.mark.parametrize(
    ("model", "required"),
    [
        (RqAsset, {"name", "length"}),
        (RqVehicle, {"name", "length", "plate"}),
        (RqCode, {"value"}),
    ],
)
def test_a_column_something_fills_in_is_not_required(orm, model, required):
    assert orm.backend._required_columns(model) == required


def test_a_key_the_caller_chooses_is_required(orm):
    schema = _schema(
        code=orm.input(RqCode, exclude_pk=False),
        desk=orm.input(RqDesk, exclude_pk=False),
    )
    assert shape(schema, "RqCodeInput") == {"value": "String!"}
    assert shape(schema, "RqDeskInput") == {"id": "Int"}
