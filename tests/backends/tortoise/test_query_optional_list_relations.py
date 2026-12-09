from types import SimpleNamespace

import pytest

from strawberry_orm import StrawberryORM
from tests.abstract.query_optional_list_relations import (
    AbstractTestQueryOptionalListRelations,
)
from tests.backends.tortoise.models import Post, User


@pytest.fixture
def orm():
    return StrawberryORM.for_tortoise(lazy_resolution="off", warn_missing_scope=False)


@pytest.fixture
def models(tortoise_db):
    return SimpleNamespace(User=User, Post=Post)


class TestQueryOptionalListRelations(AbstractTestQueryOptionalListRelations):
    @pytest.fixture(autouse=True)
    def _seed(self, seed):
        pass

    async def run(self, schema, query):
        return await schema.execute(query)

    @staticmethod
    def published_only(qs):
        return qs.filter(is_published=True)

    async def load_users(self):
        return list(await User.all().order_by("id"))
