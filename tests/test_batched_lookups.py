"""The pieces of ``batch_writes=True`` no one backend's write shows on its own.

How a batched statement's rows are handed to its lookups, what a backend
does with a key it cannot read in one, and a call no write makes.
"""

from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import Column, Integer, String, create_engine, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Session

from strawberry_orm import AbstractRepo
from strawberry_orm.backends._base import BaseBackend
from strawberry_orm.backends.sqlalchemy import SQLAlchemyBackend
from strawberry_orm.backends.tortoise import TortoiseBackend
from strawberry_orm.upserts import (
    _chunks,
    _hashable,
    _Prefetched,
    loose_key,
    match_lookups,
)


def by_name(row: Any, name: str) -> Any:
    return row[name]


class TestLooseKey:
    def test_text_is_folded_as_a_collation_may_fold_it(self):
        assert loose_key(["Café "]) == loose_key(["cafe"])
        assert loose_key(["ＧＯ"]) == loose_key(["go"])
        assert loose_key(["go"]) != loose_key(["og"])

    def test_anything_else_is_compared_as_it_is(self):
        assert loose_key([1, None]) == (1, None)
        assert loose_key(["1"]) != loose_key([1])


class TestMatchLookups:
    def test_each_lookup_gets_the_rows_holding_its_values(self):
        rows = [{"name": "Go"}, {"name": "rust"}, {"name": "rust"}]
        lookups = [{"name": "go"}, {"name": "rust"}, {"name": "zig"}, {"name": "go"}]

        found = match_lookups(lookups, rows, by_name, limit=9)

        assert found == [[rows[0]], rows[1:], [], [rows[0]]]

    def test_lookups_that_differ_but_compare_the_same_are_left_alone(self):
        rows = [{"name": "go"}, {"name": "rust"}]
        lookups = [{"name": "go"}, {"name": "GO"}, {"name": "rust"}]

        found = match_lookups(lookups, rows, by_name, limit=9)

        assert found == [None, None, [rows[1]]]

    def test_rows_reaching_the_limit_tell_no_lookup_its_rows(self):
        rows = [{"name": "go"}, {"name": "go"}]

        assert match_lookups([{"name": "go"}], rows, by_name, limit=2) == [None]
        assert match_lookups([], [], by_name, limit=1) == []

    def test_a_row_matching_no_lookup_tells_none_its_rows(self):
        rows = [{"name": "go"}, {"name": "go-lang"}]
        lookups = [{"name": "go"}, {"name": "rust"}]

        assert match_lookups(lookups, rows, by_name, limit=9) == [None, None]

    def test_a_row_whose_value_cannot_be_compared_tells_none_its_rows(self):
        rows = [{"name": "go"}, {"name": ["unhashable"]}]

        assert match_lookups([{"name": "go"}], rows, by_name, limit=9) == [None]


def test_hashable_and_chunks():
    assert _hashable(("find", 1)) is True
    assert _hashable(["a"]) is False
    assert _hashable(("find", ["a"])) is False
    assert list(_chunks([1, 2, 3], 0)) == [[1], [2], [3]]
    assert list(_chunks([1, 2, 3], 2)) == [[1, 2], [3]]


class Bare(BaseBackend):
    def __init__(self) -> None:
        super().__init__(warn_missing_scope=False)


async def test_a_backend_without_batched_lookups_says_so():
    backend = Bare()
    calls = [
        lambda: backend._write_rows(object),
        lambda: backend._find_many_for_upsert(None, object, [], None),
        lambda: backend._get_many(None, object, [], None),
    ]
    for call in calls:
        with pytest.raises(NotImplementedError, match="upsert operation"):
            call()
    for call in (
        backend._find_many_for_upsert_async(None, object, [], None),
        backend._get_many_async(None, object, [], None),
    ):
        with pytest.raises(NotImplementedError, match="upsert operation"):
            await call


class Base(DeclarativeBase):
    pass


class Pair(Base):
    __tablename__ = "batched_pair"
    left = Column(Integer, primary_key=True)
    right = Column(Integer, primary_key=True)


class Label(Base):
    __tablename__ = "batched_label"
    id = Column(Integer, primary_key=True)
    name = Column(String, unique=True)


class TestSQLAlchemy:
    @pytest.fixture
    def session(self):
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            session.add_all([Pair(left=1, right=1), Pair(left=1, right=2)])
            session.add_all([Label(id=1, name="go"), Label(id=2, name="rust")])
            session.flush()
            yield session

    @pytest.fixture
    async def async_session(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine)() as session:
            session.add_all([Pair(left=1, right=1), Label(id=1, name="go")])
            await session.flush()
            yield session
        await engine.dispose()

    @staticmethod
    def repo() -> AbstractRepo:
        return AbstractRepo(SQLAlchemyBackend(dialect="sqlite"))

    def test_a_composite_key_is_read_one_by_one(self, session):
        info = SimpleNamespace(context={"session": session})

        found = self.repo()._get_many(Pair, [(1, 2), (9, 9), (1, 1)], info)

        assert [None if row is None else row.right for row in found] == [2, None, 1]

    async def test_a_composite_key_is_read_one_by_one_on_an_async_session(
        self, async_session
    ):
        info = SimpleNamespace(context={"session": async_session})

        found = await self.repo()._get_many_async(Pair, [(1, 1), (2, 2)], info)

        assert [None if row is None else row.right for row in found] == [1, None]

    async def test_a_sync_lookup_on_an_async_session_is_awaited(self, async_session):
        info = SimpleNamespace(context={"session": async_session})

        found = self.repo().find_many_for_upsert(
            Label, [{"name": "go"}, {"name": "zig"}], info
        )

        assert [[row.id for row in rows] for rows in await found] == [[1], []]

    def test_a_row_without_a_key_yet_is_taken_to_match_every_lookup(self, session):
        """A ``_create`` that leaves the flush to later gives a row with no key."""
        backend = SQLAlchemyBackend(dialect="sqlite", batch_writes=True)
        info = SimpleNamespace(context={"session": session})
        prefetched = _Prefetched(backend, backend._upsert_ops(info))
        by_id = ("find", Label, AbstractRepo, None, (("id", 7),))
        by_name = ("find", Label, AbstractRepo, None, (("name", "zig"),))
        prefetched.put(("get", Label, 1), [session.get(Label, 1)])
        prefetched.put(("get", Label, 9), [])
        prefetched.put(by_id, [])
        prefetched.put(by_name, [])
        made = Label(name="zig")
        session.add(made)

        prefetched.wrote(made, None, relinked=False)

        assert ("get", Label, 1) in prefetched
        assert ("get", Label, 9) not in prefetched
        assert by_id not in prefetched
        assert by_name not in prefetched

    def test_a_row_without_a_key_on_a_session_left_to_flush_matches_too(self, session):
        """With autoflush off nothing is put off, and a hook's new row has no key."""
        session.autoflush = False
        backend = SQLAlchemyBackend(dialect="sqlite", batch_writes=True)
        info = SimpleNamespace(context={"session": session})
        prefetched = _Prefetched(backend, backend._upsert_ops(info))
        by_name = ("find", Label, AbstractRepo, None, (("name", "zig"),))
        prefetched.put(by_name, [])
        made = Label(name="zig")
        session.add(made)

        prefetched.wrote(made, None, relinked=False)

        assert by_name not in prefetched


class TestTortoise:
    def test_get_many_is_async_only(self):
        repo = AbstractRepo(TortoiseBackend())

        with pytest.raises(TypeError, match="async-only"):
            repo._get_many(object, [1], SimpleNamespace())

    def test_the_sync_lookup_is_the_async_one(self):
        backend = TortoiseBackend()

        found = backend._find_many_for_upsert(None, object, [], None)

        assert hasattr(found, "__await__")
        found.close()


def test_select_is_what_scoped_starts_from():
    assert str(SQLAlchemyBackend(dialect="sqlite")._write_rows(Label)) == str(
        select(Label)
    )
