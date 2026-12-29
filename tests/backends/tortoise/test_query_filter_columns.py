"""``aggregate`` and ``compare`` in a filter (Tortoise)."""

from types import SimpleNamespace

import pytest
import pytest_asyncio
from tortoise import Tortoise, fields
from tortoise.models import Model

from strawberry_orm import StrawberryORM
from tests.abstract.query_filter_columns import (
    AWARDS,
    BADGES,
    CUSTOMERS,
    LOANS,
    PAYMENTS,
    AbstractTestFilterAggregate,
    AbstractTestFilterColumnsBudget,
    AbstractTestFilterColumnsFollowTheType,
    AbstractTestFilterCompare,
    AbstractTestFilterCompareOuter,
    kept,
    orm,
    refused,
    schema,
)

__all__ = ["kept", "orm", "refused", "schema"]


class FcCustomer(Model):
    id = fields.IntField(primary_key=True)
    name = fields.CharField(max_length=20)

    class Meta:
        table = "fc_customer"


class FcBadge(Model):
    id = fields.IntField(primary_key=True)
    name = fields.CharField(max_length=20)
    points = fields.IntField()

    class Meta:
        table = "fc_badge"


class FcLoan(Model):
    id = fields.IntField(primary_key=True)
    name = fields.CharField(max_length=20)
    customer = fields.ForeignKeyField("fc.FcCustomer", related_name="loans")
    previous = fields.ForeignKeyField("fc.FcLoan", related_name="renewals", null=True)
    badges = fields.ManyToManyField(
        "fc.FcBadge",
        through="fc_award",
        forward_key="badge_id",
        backward_key="loan_id",
        related_name="loans",
    )
    applied_on = fields.DateField(null=True)
    signed_on = fields.DateField(null=True)
    opened_at = fields.DatetimeField(null=True)
    amount = fields.DecimalField(max_digits=12, decimal_places=2, null=True)
    expected = fields.IntField()
    ratio = fields.FloatField(null=True)
    status = fields.CharField(max_length=20, null=True)

    class Meta:
        table = "fc_loan"


class FcAward(Model):
    id = fields.IntField(primary_key=True)
    loan = fields.ForeignKeyField("fc.FcLoan", related_name="awards")
    badge = fields.ForeignKeyField("fc.FcBadge", related_name="awards")

    class Meta:
        table = "fc_award"


class FcPayment(Model):
    id = fields.IntField(primary_key=True)
    name = fields.CharField(max_length=20)
    loan = fields.ForeignKeyField("fc.FcLoan", related_name="payments")
    amount = fields.DecimalField(max_digits=12, decimal_places=2, null=True)
    points = fields.IntField(null=True)
    paid_on = fields.DateField(null=True)
    received_at = fields.DatetimeField(null=True)
    status = fields.CharField(max_length=20)

    class Meta:
        table = "fc_payment"


SEED = (
    (FcCustomer, CUSTOMERS),
    (FcBadge, BADGES),
    (FcLoan, LOANS),
    (FcAward, AWARDS),
    (FcPayment, PAYMENTS),
)


@pytest.fixture
def make_orm():
    def _make(**options):
        return StrawberryORM.for_tortoise(
            lazy_resolution="off", warn_missing_scope=False, **options
        )

    return _make


@pytest_asyncio.fixture(params=[False, True], ids=["naive", "use_tz"])
async def models(request):
    await Tortoise.init(
        db_url="sqlite://:memory:", modules={"fc": [__name__]}, use_tz=request.param
    )
    await Tortoise.generate_schemas()
    for model, rows in SEED:
        for row in rows:
            read = {
                name: model._meta.fields_map[name].to_python_value(value)
                for name, value in row.items()
            }
            await model.create(**read)
    yield SimpleNamespace(
        Customer=FcCustomer, Loan=FcLoan, Payment=FcPayment, Badge=FcBadge
    )
    await Tortoise.close_connections()


@pytest.fixture
def narrow():
    return SimpleNamespace(
        exclude=lambda query, model, field, value: query.exclude(**{field: value})
    )


@pytest.fixture
def run(models):
    async def _run(schema, query):
        return await schema.execute(query, context_value={})

    return _run


class TestFilterAggregate(AbstractTestFilterAggregate):
    pass


class TestFilterColumnsBudget(AbstractTestFilterColumnsBudget):
    pass


class TestFilterColumnsFollowTheType(AbstractTestFilterColumnsFollowTheType):
    pass


class TestFilterCompare(AbstractTestFilterCompare):
    pass


class TestFilterCompareOuter(AbstractTestFilterCompareOuter):
    pass
