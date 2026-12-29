"""``aggregate`` and ``compare`` in a filter (SQLAlchemy)."""

import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import ForeignKey, Numeric, create_engine, insert
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    mapped_column,
    relationship,
)

from strawberry_orm import StrawberryORM
from tests.abstract.query_filter_columns import (
    AWARDS,
    BADGES,
    CUSTOMERS,
    LOANS,
    PAYMENTS,
    AbstractTestFilterAggregate,
    AbstractTestFilterColumnsBudget,
    AbstractTestFilterColumnsFollowTheType,
    AbstractTestFilterCompare,
    AbstractTestFilterCompareOuter,
    kept,
    orm,
    refused,
    schema,
)

__all__ = ["kept", "orm", "refused", "schema"]


class Base(DeclarativeBase):
    type_annotation_map = {Decimal: Numeric(12, 2)}


class FcCustomer(Base):
    __tablename__ = "fc_customer"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    loans: Mapped[list["FcLoan"]] = relationship(back_populates="customer")


class FcBadge(Base):
    __tablename__ = "fc_badge"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    points: Mapped[int]


class FcLoan(Base):
    __tablename__ = "fc_loan"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    customer_id: Mapped[int] = mapped_column(ForeignKey("fc_customer.id"))
    previous_id: Mapped[int | None] = mapped_column(ForeignKey("fc_loan.id"))
    applied_on: Mapped[datetime.date | None]
    signed_on: Mapped[datetime.date | None]
    opened_at: Mapped[datetime.datetime | None]
    amount: Mapped[Decimal | None]
    expected: Mapped[int]
    ratio: Mapped[float | None]
    status: Mapped[str | None]

    customer: Mapped[FcCustomer] = relationship(back_populates="loans")
    previous: Mapped["FcLoan | None"] = relationship(
        remote_side=[id], back_populates="renewals"
    )
    renewals: Mapped[list["FcLoan"]] = relationship(back_populates="previous")
    badges: Mapped[list[FcBadge]] = relationship(secondary="fc_award", viewonly=True)
    payments: Mapped[list["FcPayment"]] = relationship()


class FcAward(Base):
    __tablename__ = "fc_award"

    id: Mapped[int] = mapped_column(primary_key=True)
    loan_id: Mapped[int] = mapped_column(ForeignKey("fc_loan.id"))
    badge_id: Mapped[int] = mapped_column(ForeignKey("fc_badge.id"))


class FcPayment(Base):
    __tablename__ = "fc_payment"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    loan_id: Mapped[int] = mapped_column(ForeignKey("fc_loan.id"))
    amount: Mapped[Decimal | None]
    points: Mapped[int | None]
    paid_on: Mapped[datetime.date | None]
    received_at: Mapped[datetime.datetime | None]
    status: Mapped[str]


SEED = (
    (FcCustomer, CUSTOMERS),
    (FcBadge, BADGES),
    (FcLoan, LOANS),
    (FcAward, AWARDS),
    (FcPayment, PAYMENTS),
)


@pytest.fixture
def make_orm():
    def _make(**options):
        return StrawberryORM.for_sqlalchemy(
            dialect="sqlite", lazy_resolution="off", warn_missing_scope=False, **options
        )

    return _make


@pytest.fixture
def models():
    return SimpleNamespace(
        Customer=FcCustomer, Loan=FcLoan, Payment=FcPayment, Badge=FcBadge
    )


@pytest.fixture
def narrow():
    return SimpleNamespace(
        exclude=lambda query, model, field, value: query.where(
            getattr(model, field) != value
        )
    )


@pytest.fixture
def run():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        for model, rows in SEED:
            session.execute(insert(model), rows)
        session.commit()

        async def _run(schema, query):
            return schema.execute_sync(query, context_value={"session": session})

        yield _run


class TestFilterAggregate(AbstractTestFilterAggregate):
    pass


class TestFilterColumnsBudget(AbstractTestFilterColumnsBudget):
    pass


class TestFilterColumnsFollowTheType(AbstractTestFilterColumnsFollowTheType):
    pass


class TestFilterCompare(AbstractTestFilterCompare):
    pass


class TestFilterCompareOuter(AbstractTestFilterCompareOuter):
    pass
