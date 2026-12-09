from types import SimpleNamespace

import pytest
from sqlalchemy import select

from strawberry_orm import StrawberryORM
from tests.abstract.query_optional_list_relations import (
    AbstractTestQueryOptionalListRelations,
)
from tests.backends.sqlalchemy.models import Post, User


@pytest.fixture
def orm():
    return StrawberryORM.for_sqlalchemy(
        dialect="sqlite", lazy_resolution="off", warn_missing_scope=False
    )


@pytest.fixture
def models():
    return SimpleNamespace(User=User, Post=Post)


class TestQueryOptionalListRelations(AbstractTestQueryOptionalListRelations):
    @pytest.fixture(autouse=True)
    def _session(self, sa_session, seed):
        self.session = sa_session

    async def run(self, schema, query):
        return await schema.execute(query, context_value={"session": self.session})

    @staticmethod
    def published_only(qs):
        return qs.where(Post.is_published.is_(True))

    async def load_users(self):
        return list(self.session.scalars(select(User).order_by(User.id)))
