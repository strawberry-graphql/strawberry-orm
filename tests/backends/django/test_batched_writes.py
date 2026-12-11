from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest import mock

from django.db.backends.utils import CursorWrapper

from tests.abstract.batched_writes import (
    AbstractTestBatchedWrites,
    AbstractTestBatchHooksCalledDirectly,
)
from tests.backends.django.test_write_path_authorization import (  # noqa: F401
    _on_db_thread,
    writes,
)


class TestBatchedWrites(AbstractTestBatchedWrites):
    @staticmethod
    @asynccontextmanager
    async def statements(db: Any) -> AsyncIterator[dict[str, Any]]:
        """Every thread's, as a sync write runs on the database thread."""
        counted: dict[str, Any] = {"n": 0, "sql": []}

        def counting(original: Any) -> Any:
            def run(self: Any, sql: str, *args: Any, **kwargs: Any) -> Any:
                counted["n"] += 1
                counted["sql"].append(sql)
                return original(self, sql, *args, **kwargs)

            return run

        with (
            mock.patch.object(
                CursorWrapper, "execute", counting(CursorWrapper.execute)
            ),
            mock.patch.object(
                CursorWrapper, "executemany", counting(CursorWrapper.executemany)
            ),
        ):
            yield counted


class TestBatchHooksCalledDirectly(AbstractTestBatchHooksCalledDirectly):
    @staticmethod
    async def fetch(db: Any, query: Any) -> list[Any]:
        return await _on_db_thread(lambda: list(query))
