"""``count`` on a relation's filter (Tortoise)."""

from types import SimpleNamespace

import pytest
import pytest_asyncio
from tortoise import Tortoise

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
from tests.backends.tortoise.models import Comment, Post, Tag, User
from tests.backends.tortoise.test_write_link_rows import LrClub, LrMembership, LrPerson

__all__ = ["matched", "refused"]


@pytest.fixture
def make_orm():
    def _make(**options):
        return StrawberryORM.for_tortoise(
            lazy_resolution="off", warn_missing_scope=False, **options
        )

    return _make


@pytest.fixture
def orm(make_orm):
    return make_orm()


@pytest.fixture
def models(tortoise_db):
    return SimpleNamespace(User=User, Post=Post, Tag=Tag, Comment=Comment)


@pytest.fixture
def narrow():
    return SimpleNamespace(
        exclude=lambda query, model, field, value: query.exclude(**{field: value})
    )


@pytest_asyncio.fixture
async def run(seed):
    async def _run(schema, query, variables=None):
        return await schema.execute(query, variable_values=variables, context_value={})

    return _run


@pytest_asyncio.fixture
async def clubs(orm):
    await Tortoise.init(
        db_url="sqlite://:memory:", modules={"lr_link_rows": [LrClub.__module__]}
    )
    await Tortoise.generate_schemas()
    club = await LrClub.create(name="Chess")
    person = await LrPerson.create(name="Ann")
    for _ in range(2):
        await LrMembership.create(club=club, person=person)
    schema = make_club_schema(orm, LrPerson, LrClub)

    async def _run(query):
        return await schema.execute(query, context_value={})

    yield _run
    await Tortoise.close_connections()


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
