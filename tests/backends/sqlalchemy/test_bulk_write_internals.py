"""Which of a write's SQLAlchemy rows ``batch_writes`` leaves to the session's next flush."""

from sqlalchemy import (
    Column,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import declarative_base

from strawberry_orm.backends import sqlalchemy as backend

Base = declarative_base()


class Coded(Base):
    __tablename__ = "bw_coded"
    __table_args__ = (
        UniqueConstraint("first", "last"),
        Index("bw_coded_slug", "slug", unique=True),
        Index("bw_coded_note", "note"),
    )
    id = Column(Integer, primary_key=True)
    first = Column(String)
    last = Column(String)
    slug = Column(String)
    code = Column(String, unique=True)
    note = Column(String)
    body = Column(String)


class SubCoded(Coded):
    __tablename__ = "bw_sub_coded"
    id = Column(Integer, ForeignKey("bw_coded.id"), primary_key=True)
    extra = Column(String)


class Lowered(Base):
    __tablename__ = "bw_lowered"
    __table_args__ = (Index("bw_lowered_code", func.lower("code"), unique=True),)
    id = Column(Integer, primary_key=True)
    code = Column(String)


def test_the_attributes_a_unique_constraint_or_index_covers():
    assert backend._unique_attrs(Coded.__mapper__) == {"first", "last", "slug", "code"}
    assert backend._unique_attrs(SubCoded.__mapper__) == {
        "first",
        "last",
        "slug",
        "code",
    }
    assert backend._unique_attrs(Lowered.__mapper__) is None


def test_a_save_writing_a_unique_column_is_not_left_for_later():
    row = Coded(id=1, body="b", code="c")

    assert backend._changes_unique(row, ["code"])
    assert not backend._changes_unique(Coded(), ["body"])
    assert backend._changes_unique(Lowered(code="x"), [])
