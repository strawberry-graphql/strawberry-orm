from types import SimpleNamespace

import pytest
from asgiref.sync import sync_to_async

from strawberry_orm import StrawberryORM
from tests.abstract.query_null_to_one_relations import (
    AbstractTestQueryNullToOneRelations,
)
from tests.backends.django.models import Comment


@pytest.fixture
def orm():
    return StrawberryORM.for_django(lazy_resolution="off", warn_missing_scope=False)


@pytest.fixture
def models():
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
        return await sync_to_async(
            lambda: schema.execute_sync(query), thread_sensitive=True
        )()

    async def load_comments(self):
        return await sync_to_async(
            lambda: list(Comment.objects.order_by("id")), thread_sensitive=True
        )()
