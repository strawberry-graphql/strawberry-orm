"""The columns a create requires (SQLAlchemy)."""

import datetime

import pytest
import strawberry
from sqlalchemy import (
    Computed,
    FetchedValue,
    ForeignKey,
    Identity,
    String,
    create_engine,
    func,
    select,
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    MappedAsDataclass,
    Session,
    column_property,
    mapped_column,
    relationship,
)

from strawberry_orm import StrawberryORM
from tests.abstract.mutation_node_input_relations import _schema, shape
from tests.abstract.required_columns import AbstractTestRequiredColumns


class Base(DeclarativeBase):
    pass


class Desk(Base):
    __tablename__ = "rq_desk"

    id: Mapped[int] = mapped_column(primary_key=True)


class TicketModel(Base):
    __tablename__ = "rq_ticket"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(50))
    seats: Mapped[int]
    note: Mapped[str | None] = mapped_column(String(50))
    status: Mapped[str] = mapped_column(String(20), default="open")
    priority: Mapped[int] = mapped_column(server_default="3")
    opened_at: Mapped[datetime.datetime] = mapped_column(default=datetime.datetime.now)
    desk_id: Mapped[int] = mapped_column(ForeignKey("rq_desk.id"))


TicketModel.__name__ = "Ticket"


@pytest.fixture
def orm():
    return StrawberryORM.for_sqlalchemy(
        dialect="sqlite", lazy_resolution="off", warn_missing_scope=False
    )


@pytest.fixture
def Ticket():
    return TicketModel


@pytest.fixture
def insert():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Desk(id=1))
        session.commit()

        async def insert(**values):
            session.add(TicketModel(**values))
            session.commit()

        yield insert
    engine.dispose()


class TestRequiredColumns(AbstractTestRequiredColumns):
    pass


# -- Columns only SQLAlchemy fills in -------------------------------------------


class Asset(Base):
    __tablename__ = "rq_asset"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(50))
    version: Mapped[int] = mapped_column()
    serial: Mapped[int] = mapped_column(Identity())
    doubled: Mapped[int] = mapped_column(Computed("id * 2"))
    audited_by: Mapped[str] = mapped_column(server_default=FetchedValue())

    __mapper_args__ = {"version_id_col": version}


Asset.shouted = column_property(func.upper(Asset.name))


class Vehicle(Asset):
    """Its key is the asset's, which the asset's table numbers."""

    __tablename__ = "rq_vehicle"

    id: Mapped[int] = mapped_column(ForeignKey("rq_asset.id"), primary_key=True)
    plate: Mapped[str] = mapped_column(String(10))


class Code(Base):
    __tablename__ = "rq_code"

    value: Mapped[str] = mapped_column(String(10), primary_key=True)


class Badge(MappedAsDataclass, Base):
    __tablename__ = "rq_badge"

    id: Mapped[int] = mapped_column(primary_key=True, init=False)
    holder: Mapped[str] = mapped_column(String(50))
    color: Mapped[str] = mapped_column(String(10), default="blue")
    code: Mapped[str] = mapped_column(String(10), default_factory=lambda: "new")


@pytest.mark.parametrize(
    ("model", "required"),
    [
        (Asset, {"name"}),
        (Vehicle, {"name", "plate"}),
        (Badge, {"holder"}),
        (Code, {"value"}),
    ],
)
def test_a_column_something_fills_in_is_not_required(orm, model, required):
    assert orm.backend._required_columns(model) == required


def test_a_key_the_caller_chooses_is_required(orm):
    schema = _schema(
        code=orm.input(Code, exclude_pk=False), desk=orm.input(Desk, exclude_pk=False)
    )
    assert shape(schema, "CodeInput") == {"value": "String!"}
    assert shape(schema, "DeskInput") == {"id": "Int"}


class Shelf(Base):
    __tablename__ = "rq_shelf"

    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column(String(20))
    jars: Mapped[list["Jar"]] = relationship(
        primaryjoin="Shelf.id == foreign(Jar.shelf_number)"
    )


class Jar(Base):
    """On a shelf by a plain column: no ``ForeignKey`` says it is a link."""

    __tablename__ = "rq_jar"

    id: Mapped[int] = mapped_column(primary_key=True)
    content: Mapped[str] = mapped_column(String(20))
    shelf_number: Mapped[int]


def test_a_column_the_parents_relation_sets_is_not_required_of_the_child(orm):
    """Under its parent, sending it is refused, so it cannot be asked for."""
    ShelfInput = orm.mutations.upsert_node_input(
        model=Shelf,
        project={
            "_meta": {"name": "Shelf", "create": True, "upsert": {"where": ["label"]}},
            "jars": {"_meta": {"name": "Jar", "create": True}},
        },
        name="ShelfInput",
    )

    @strawberry.type
    class Query:
        ok: bool = True

    @strawberry.type
    class Mutation:
        @strawberry.mutation
        def shelve(self, info: strawberry.Info, input: ShelfInput) -> int:
            return orm.apply_upsert(input, info).id

    schema = orm.schema(query=Query, mutation=Mutation)
    assert shape(schema, "JarCreate") == {"content": "String!", "shelfNumber": "Int"}

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        result = schema.execute_sync(
            'mutation { shelve(input: { where: { label: "A" } create: {'
            ' jars: [{ create: { content: "plums" } }] } }) }',
            context_value={"session": session},
        )
        assert result.errors is None
        jar = session.scalars(select(Jar)).one()
        assert (jar.content, jar.shelf_number) == ("plums", result.data["shelve"])
    engine.dispose()
