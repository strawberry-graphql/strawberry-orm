"""``aggregate`` and ``compare`` in a filter (Django)."""

from types import SimpleNamespace

import pytest
import pytest_asyncio
from django.db import connection
from django.db import models as fields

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
from tests.backends.django.test_write_path_authorization import _on_db_thread

__all__ = ["kept", "orm", "refused", "schema"]


class FcCustomer(fields.Model):
    name = fields.CharField(max_length=20)

    class Meta:
        app_label = "testapp"
        db_table = "fc_customer"


class FcBadge(fields.Model):
    name = fields.CharField(max_length=20)
    points = fields.IntegerField()

    class Meta:
        app_label = "testapp"
        db_table = "fc_badge"


class FcLoan(fields.Model):
    name = fields.CharField(max_length=20)
    customer = fields.ForeignKey(
        FcCustomer, on_delete=fields.CASCADE, related_name="loans"
    )
    previous = fields.ForeignKey(
        "self", on_delete=fields.CASCADE, related_name="renewals", null=True
    )
    badges = fields.ManyToManyField(FcBadge, through="FcAward", related_name="+")
    applied_on = fields.DateField(null=True)
    signed_on = fields.DateField(null=True)
    opened_at = fields.DateTimeField(null=True)
    amount = fields.DecimalField(max_digits=12, decimal_places=2, null=True)
    expected = fields.IntegerField()
    ratio = fields.FloatField(null=True)
    status = fields.CharField(max_length=20, null=True)

    class Meta:
        app_label = "testapp"
        db_table = "fc_loan"


class FcAward(fields.Model):
    loan = fields.ForeignKey(FcLoan, on_delete=fields.CASCADE)
    badge = fields.ForeignKey(FcBadge, on_delete=fields.CASCADE)

    class Meta:
        app_label = "testapp"
        db_table = "fc_award"


class FcPayment(fields.Model):
    name = fields.CharField(max_length=20)
    loan = fields.ForeignKey(FcLoan, on_delete=fields.CASCADE, related_name="payments")
    amount = fields.DecimalField(max_digits=12, decimal_places=2, null=True)
    points = fields.IntegerField(null=True)
    paid_on = fields.DateField(null=True)
    received_at = fields.DateTimeField(null=True)
    status = fields.CharField(max_length=20)

    class Meta:
        app_label = "testapp"
        db_table = "fc_payment"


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
        return StrawberryORM.for_django(
            lazy_resolution="off", warn_missing_scope=False, **options
        )

    return _make


@pytest_asyncio.fixture
async def models(setup_tables):
    def seed():
        existing = connection.introspection.table_names()
        with connection.schema_editor() as editor:
            for model, _ in SEED:
                if model._meta.db_table not in existing:
                    editor.create_model(model)
        for model, _ in reversed(SEED):
            model.objects.all().delete()
        for model, rows in SEED:
            model.objects.bulk_create(model(**row) for row in rows)

    await _on_db_thread(seed)
    return SimpleNamespace(
        Customer=FcCustomer, Loan=FcLoan, Payment=FcPayment, Badge=FcBadge
    )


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
