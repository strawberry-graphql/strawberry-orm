"""``count`` on a relation's filter (Django)."""

from types import SimpleNamespace

import pytest
import pytest_asyncio

from strawberry_orm import StrawberryORM
from tests.abstract.query_filter_relation_count import (
    AbstractTestRelationCountBounds,
    AbstractTestRelationCountBudget,
    AbstractTestRelationCountComposes,
    AbstractTestRelationCountInput,
    AbstractTestRelationCountRefusals,
    AbstractTestRelationCountRepeatedLinks,
    AbstractTestRelationCountScoping,
    AbstractTestUnknownFilterKey,
    make_club_schema,
    matched,
    refused,
)
from tests.backends.django.models import Comment, Post, Tag, User
from tests.backends.django.test_write_link_rows import (
    LrClub,
    LrMembership,
    LrPerson,
    _create_tables,
)
from tests.backends.django.test_write_path_authorization import _on_db_thread

__all__ = ["matched", "refused"]


@pytest.fixture
def make_orm():
    def _make(**options):
        return StrawberryORM.for_django(
            lazy_resolution="off", warn_missing_scope=False, **options
        )

    return _make


@pytest.fixture
def orm(make_orm):
    return make_orm()


@pytest.fixture
def models():
    return SimpleNamespace(User=User, Post=Post, Tag=Tag, Comment=Comment)


@pytest.fixture
def narrow():
    return SimpleNamespace(
        exclude=lambda query, model, field, value: query.exclude(**{field: value})
    )


@pytest.fixture
def run(seed):
    async def _run(schema, query, variables=None):
        return await schema.execute(query, variable_values=variables, context_value={})

    return _run


@pytest_asyncio.fixture
async def clubs(orm, setup_tables):
    def seed():
        _create_tables()
        club = LrClub.objects.create(name="Chess")
        person = LrPerson.objects.create(name="Ann")
        for _ in range(2):
            LrMembership.objects.create(club=club, person=person)

    await _on_db_thread(seed)
    schema = make_club_schema(orm, LrPerson, LrClub)

    async def _run(query):
        return await schema.execute(query, context_value={})

    return _run


class TestRelationCountBounds(AbstractTestRelationCountBounds):
    pass


class TestRelationCountComposes(AbstractTestRelationCountComposes):
    pass


class TestRelationCountScoping(AbstractTestRelationCountScoping):
    pass


class TestRelationCountRefusals(AbstractTestRelationCountRefusals):
    pass


class TestRelationCountBudget(AbstractTestRelationCountBudget):
    pass


class TestRelationCountInput(AbstractTestRelationCountInput):
    pass


class TestRelationCountRepeatedLinks(AbstractTestRelationCountRepeatedLinks):
    pass


class TestUnknownFilterKey(AbstractTestUnknownFilterKey):
    pass
