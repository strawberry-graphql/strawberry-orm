from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from tests.abstract.batched_writes import (
    AbstractTestBatchedWrites,
    AbstractTestBatchHooksCalledDirectly,
)
from tests.backends.tortoise.test_write_path_authorization import writes  # noqa: F401


class TestBatchedWrites(AbstractTestBatchedWrites):
    @staticmethod
    @asynccontextmanager
    async def statements(db: Any) -> AsyncIterator[dict[str, Any]]:
        """Traced on the SQLite connection, which a transaction's client shares."""
        from tortoise import connections

        connection = connections.get("default")._connection
        counted: dict[str, Any] = {"n": 0, "sql": []}

        def count(statement: str) -> None:
            counted["n"] += 1
            counted["sql"].append(statement)

        await connection.set_trace_callback(count)
        try:
            yield counted
        finally:
            await connection.set_trace_callback(None)


class TestBatchHooksCalledDirectly(AbstractTestBatchHooksCalledDirectly):
    @staticmethod
    async def fetch(db: Any, query: Any) -> list[Any]:
        return list(await query)
