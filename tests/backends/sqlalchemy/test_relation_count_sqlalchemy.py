"""``count`` across relationships only SQLAlchemy's mapper declares.

A related row with a key of two columns behind a ``secondary``, and scopes that
join, limit through ``with_loader_criteria``, or narrow a relationship back to
its own table through a ``secondary``.
"""

import pytest
import strawberry
from sqlalchemy import (
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    Table,
    create_engine,
)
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


class Base(DeclarativeBase):
    pass


# No key of its own, so one pair can be linked more than once.
box_part = Table(
    "rc_box_part",
    Base.metadata,
    Column("box_id", ForeignKey("rc_box.id")),
    Column("maker", Integer),
    Column("number", Integer),
    ForeignKeyConstraint(["maker", "number"], ["rc_part.maker", "rc_part.number"]),
)
follows = Table(
    "rc_follows",
    Base.metadata,
    Column("follower_id", ForeignKey("rc_box.id")),
    Column("followed_id", ForeignKey("rc_box.id")),
)


class Part(Base):
    __tablename__ = "rc_part"

    maker: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str]


class Box(Base):
    __tablename__ = "rc_box"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    parts: Mapped[list[Part]] = relationship(secondary=box_part)
    follows: Mapped[list["Box"]] = relationship(
        secondary=follows,
        primaryjoin=id == follows.c.follower_id,
        secondaryjoin=id == follows.c.followed_id,
    )


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all(
            [
                *(Box(id=i, name=name) for i, name in enumerate("abc", 1)),
                Part(maker=1, number=1, label="bolt"),
                Part(maker=1, number=2, label="nut"),
            ]
        )
        session.flush()
        links = [(1, 1, 1), (1, 1, 1), (1, 1, 2), (2, 1, 2), (2, 1, 2)]
        session.execute(
            box_part.insert(),
            [{"box_id": b, "maker": m, "number": n} for b, m, n in links],
        )
        # a follows b twice and c once; b follows c.
        session.execute(
            follows.insert(),
            [
                {"follower_id": a, "followed_id": b}
                for a, b in [(1, 2), (1, 2), (1, 3), (2, 3)]
            ],
        )
        session.commit()
        yield session


@pytest.fixture
def boxes(session):
    """``boxes(relation_filter, **scopes)``: the names of the boxes it keeps."""

    def _boxes(object_, part_scope=None):
        orm = StrawberryORM.for_sqlalchemy(
            dialect="sqlite", lazy_resolution="off", warn_missing_scope=False
        )

        class PartType:
            maker: auto
            number: auto
            label: auto

        if part_scope is not None:
            PartType.scope_rows = classmethod(
                lambda cls, query, info: part_scope(query)
            )
        PartType = orm.type(Part, name="RcPart", filters=orm.filter(Part))(PartType)

        class BoxType:
            id: auto
            name: auto
            parts: list[PartType]

        BoxType.__annotations__["follows"] = list[BoxType]
        orm.type(Box, name="RcBox", filters=orm.filter(Box))(BoxType)

        @strawberry.type
        class Query:
            boxes: list[BoxType] = orm.field.auto()

        result = orm.schema(query=Query).execute_sync(
            f"{{ boxes(filter: {{ object: {object_} }}) {{ name }} }}",
            context_value={"session": session},
        )
        assert result.errors is None, result.errors
        return "".join(sorted(row["name"] for row in result.data["boxes"]))

    return _boxes


@pytest.mark.parametrize(
    ("count", "names"),
    [("exact: 2", "a"), ("exact: 1", "b"), ("exact: 0", "c"), ("lte: 1", "bc")],
)
def test_a_composite_key_through_a_secondary(boxes, count, names):
    assert boxes(f"{{ parts: {{ count: {{ {count} }} }} }}") == names


@pytest.mark.parametrize(
    "scope",
    [
        lambda query: query.where(Part.label != "nut"),
        lambda query: query.join(box_part).where(Part.label != "nut"),
        lambda query: query.options(with_loader_criteria(Part, Part.label != "nut")),
    ],
    ids=["where", "join", "loader criteria"],
)
def test_hidden_rows_are_not_counted_however_the_scope_hides_them(boxes, scope):
    assert boxes("{ parts: { count: { exact: 1 } } }", scope) == "a"
    assert boxes("{ parts: { count: { exact: 0 } } }", scope) == "bc"


def test_a_secondary_back_to_the_same_table(boxes):
    count = "{ follows: { count: %s } }"
    assert boxes(count % "{ exact: 2 }") == "a"
    # Followed boxes that follow one themselves, and those that follow none.
    one = "{ where: { object: { follows: { count: { exact: 1 } } } }, exact: 1 }"
    none = "{ where: { object: { follows: { count: { exact: 0 } } } }, exact: 1 }"
    assert boxes(count % one) == "a"
    assert boxes(count % none) == "ab"
    # Within the EXISTS of an object hop on the same table.
    assert boxes(f"{{ follows: {{ object: {count % '{ exact: 1 }'} }} }}") == "a"
