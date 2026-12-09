from types import SimpleNamespace

import pytest

from strawberry_orm import StrawberryORM
from tests.abstract.query_null_to_one_relations import (
    AbstractTestQueryNullToOneRelations,
)
from tests.backends.tortoise.models import Comment


@pytest.fixture
def orm():
    return StrawberryORM.for_tortoise(lazy_resolution="off", warn_missing_scope=False)


@pytest.fixture
def models(tortoise_db):
    return SimpleNamespace(Comment=Comment)


@pytest.fixture
def narrow():
    return SimpleNamespace(
        exclude=lambda query, model, field, value: query.exclude(**{field: value}),
    )


class TestQueryNullToOneRelations(AbstractTestQueryNullToOneRelations):
    @pytest.fixture(autouse=True)
    def _seed(self, seed):
        pass

    async def run(self, schema, query):
        return await schema.execute(query)

    async def load_comments(self):
        return list(await Comment.all().order_by("id"))
