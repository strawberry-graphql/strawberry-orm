"""``aggregate`` and ``compare`` across relationships only SQLAlchemy declares.

The rows ``test_relation_count_sqlalchemy.py`` counts, and a relationship to a
class that shares its table with another.
"""

import datetime

import pytest
import strawberry
from sqlalchemy import ForeignKey, create_engine, select
from sqlalchemy.dialects import mysql, postgresql
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    mapped_column,
    relationship,
    with_loader_criteria,
)

from strawberry_orm import StrawberryORM
from strawberry_orm.types import auto
from tests.backends.sqlalchemy.test_relation_count_sqlalchemy import (
    Part,
    box_part,
    boxes,
    session,
)

__all__ = ["boxes", "session"]

TOTAL = "{ parts: { aggregate: { sum: { number: { exact: %s } } } } }"
#: Parts of a number the box's own id is no less than.
OWN = '{ parts: { compare: { field: "number", lte: { outer: { field: "id" } } } } }'


def test_a_composite_key_through_a_secondary(boxes):
    """A part linked twice is read once."""
    assert boxes(TOTAL % 3) == "a"
    assert boxes(TOTAL % 2) == "b"
    assert boxes(TOTAL % 0) == "c"
    assert boxes(OWN) == "ab"


@pytest.mark.parametrize(
    "scope",
    [
        lambda query: query.where(Part.label != "nut"),
        lambda query: query.join(box_part).where(Part.label != "nut"),
        lambda query: query.options(with_loader_criteria(Part, Part.label != "nut")),
    ],
    ids=["where", "join", "loader criteria"],
)
def test_hidden_rows_are_not_read_however_the_scope_hides_them(boxes, scope):
    assert boxes(TOTAL % 1, scope) == "a"
    assert boxes(TOTAL % 0, scope) == "bc"
    assert boxes(OWN, scope) == "a"


def test_a_secondary_back_to_the_same_table(boxes):
    # a follows b and c, and b follows c.
    total = "{ follows: { aggregate: { sum: { id: { exact: %s } } } } }"
    assert boxes(total % 5) == "a"
    assert boxes(total % 3) == "b"
    assert boxes(f"{{ follows: {{ object: {total % 3} }} }}") == "a"
    far = (
        '{ follows: { object: { follows: { compare: { field: "id", '
        'gt: { outer: { field: "id", up: 2 }, plus: 1 } } } } } }'
    )
    assert boxes(far) == "a"


class Base(DeclarativeBase):
    pass


class Keeper(Base):
    __tablename__ = "fs_keeper"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    limit: Mapped[int]
    since: Mapped[datetime.date]
    cats: Mapped[list["Cat"]] = relationship()


class Animal(Base):
    __tablename__ = "fs_animal"
    __mapper_args__ = {"polymorphic_on": "kind", "polymorphic_identity": "animal"}

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str]
    weight: Mapped[int]
    born: Mapped[datetime.date]
    keeper_id: Mapped[int] = mapped_column(ForeignKey("fs_keeper.id"))


class Cat(Animal):
    __mapper_args__ = {"polymorphic_identity": "cat"}


class Tabby(Cat):
    __mapper_args__ = {"polymorphic_identity": "tabby"}


@pytest.fixture
def make_filter():
    """``make_filter(**filter_)``: the backend, and *filter_* of keepers."""

    def _make(dialect, text):
        orm = StrawberryORM.for_sqlalchemy(
            dialect=dialect, lazy_resolution="off", warn_missing_scope=False
        )

        @orm.type(Cat, name="FsCat", filters=orm.filter(Cat))
        class CatType:
            id: auto
            weight: auto
            born: auto

        @orm.type(Keeper, name="FsKeeper", filters=orm.filter(Keeper))
        class KeeperType:
            name: auto
            limit: auto
            since: auto
            cats: list[CatType]

        @strawberry.type
        class Query:
            keepers: list[KeeperType] = orm.field.auto()

        return orm.schema(query=Query), (
            f"{{ keepers(filter: {{ object: {{ cats: {text} }} }}) {{ name }} }}"
        )

    return _make


@pytest.mark.parametrize(
    ("filter_", "names"),
    [
        ('{ compare: { field: "weight", gt: { outer: { field: "limit" } } } }', "a"),
        ("{ aggregate: { sum: { weight: { exact: 9 } } } }", "a"),
        ("{ aggregate: { sum: { weight: { exact: 0 } } } }", "b"),
    ],
)
def test_a_class_sharing_its_table_is_read_without_the_others(
    make_filter, filter_, names
):
    """b keeps only an animal that is no cat."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    day = datetime.date(2026, 1, 1)
    with Session(engine) as session:
        session.add_all(
            [Keeper(id=i, name=n, limit=5, since=day) for i, n in ((1, "a"), (2, "b"))]
        )
        session.flush()
        session.add_all(
            [
                Cat(weight=2, born=day, keeper_id=1),
                Tabby(weight=7, born=day, keeper_id=1),
                Animal(weight=50, born=day, keeper_id=1),
                Animal(weight=50, born=day, keeper_id=2),
            ]
        )
        session.commit()
        schema, query = make_filter("sqlite", filter_)
        result = schema.execute_sync(query, context_value={"session": session})
    assert result.errors is None, result.errors
    assert "".join(row["name"] for row in result.data["keepers"]) == names


MONTH = (
    '{ compare: { field: "born", gt: { outer: { field: "since" }, plus: "P30D" } } }'
)


def test_a_duration_is_added_as_an_interval(make_filter):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    schema, query = make_filter("postgresql", MONTH)
    found = []

    class Recording(Session):
        def execute(self, statement, *args, **kwargs):
            found.append(str(statement.compile(dialect=postgresql.dialect())))
            return super().execute(select(Keeper).where(Keeper.id == 0))

    with Recording(engine) as session:
        schema.execute_sync(query, context_value={"session": session})
    assert "fs_animal_1.born > fs_keeper.since + %(since_1)s" in found[0]


def test_a_duration_needs_postgresql_or_sqlite(make_filter):
    engine = create_engine("sqlite://")
    schema, query = make_filter(mysql.dialect.name, MONTH)
    with Session(engine) as session:
        result = schema.execute_sync(query, context_value={"session": session})
    assert result.errors[0].message == (
        "Adding a duration in a filter is supported on PostgreSQL and SQLite, "
        "not mysql."
    )
