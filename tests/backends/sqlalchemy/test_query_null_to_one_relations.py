from types import SimpleNamespace

import pytest
from sqlalchemy import select

from strawberry_orm import StrawberryORM
from tests.abstract.query_null_to_one_relations import (
    AbstractTestQueryNullToOneRelations,
)
from tests.backends.sqlalchemy.models import Comment


@pytest.fixture
def orm():
    return StrawberryORM.for_sqlalchemy(
        dialect="sqlite", lazy_resolution="off", warn_missing_scope=False
    )


@pytest.fixture
def models():
    return SimpleNamespace(Comment=Comment)


@pytest.fixture
def narrow():
    return SimpleNamespace(
        exclude=lambda query, model, field, value: query.where(
            getattr(model, field) != value
        ),
    )


class TestQueryNullToOneRelations(AbstractTestQueryNullToOneRelations):
    @pytest.fixture(autouse=True)
    def _session(self, sa_session, seed):
        self.session = sa_session

    async def run(self, schema, query):
        return await schema.execute(query, context_value={"session": self.session})

    async def load_comments(self):
        return list(self.session.scalars(select(Comment).order_by(Comment.id)))
