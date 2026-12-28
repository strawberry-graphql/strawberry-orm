"""``count`` on a relation's filter (SQLAlchemy)."""

from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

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
from tests.backends.sqlalchemy.models import Comment, Post, Tag, User
from tests.backends.sqlalchemy.test_write_link_rows import (
    Base,
    LrClub,
    LrMembership,
    LrPerson,
)

__all__ = ["matched", "refused"]


@pytest.fixture
def make_orm():
    def _make(**options):
        return StrawberryORM.for_sqlalchemy(
            dialect="sqlite", lazy_resolution="off", warn_missing_scope=False, **options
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
        exclude=lambda query, model, field, value: query.where(
            getattr(model, field) != value
        )
    )


@pytest.fixture
def run(sa_session, seed):
    async def _run(schema, query, variables=None):
        return schema.execute_sync(
            query, variable_values=variables, context_value={"session": sa_session}
        )

    return _run


@pytest.fixture
def clubs(orm):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    schema = make_club_schema(orm, LrPerson, LrClub)
    with Session(engine) as session:
        club, person = LrClub(name="Chess"), LrPerson(name="Ann")
        session.add_all([club, person])
        session.flush()
        for _ in range(2):
            session.add(LrMembership(club_id=club.id, person_id=person.id))
        session.commit()

        async def _run(query):
            return schema.execute_sync(query, context_value={"session": session})

        yield _run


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
