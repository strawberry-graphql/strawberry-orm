from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import event

from tests.abstract.batched_writes import (
    AbstractTestBatchedWrites,
    AbstractTestBatchHooksCalledDirectly,
)
from tests.abstract.write_path_authorization import resolve
from tests.backends.sqlalchemy.test_write_path_authorization import (  # noqa: F401
    writes,
)


class TestBatchedWrites(AbstractTestBatchedWrites):
    @staticmethod
    @asynccontextmanager
    async def statements(db: Any) -> AsyncIterator[dict[str, Any]]:
        session = getattr(db.session, "sync_session", db.session)
        engine = session.get_bind()
        counted: dict[str, Any] = {"n": 0, "sql": []}

        def count(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
            counted["n"] += 1
            counted["sql"].append(statement)

        event.listen(engine, "before_cursor_execute", count)
        try:
            yield counted
        finally:
            event.remove(engine, "before_cursor_execute", count)


class TestBatchHooksCalledDirectly(AbstractTestBatchHooksCalledDirectly):
    @staticmethod
    async def fetch(db: Any, query: Any) -> list[Any]:
        return list((await resolve(db.session.execute(query))).scalars())
