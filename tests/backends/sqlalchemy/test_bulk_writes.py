from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import delete, event

from tests.abstract.bulk_writes import AbstractTestBulkWrites
from tests.backends.sqlalchemy.test_batched_writes import TestBatchedWrites
from tests.backends.sqlalchemy.test_write_path_authorization import (  # noqa: F401
    writes,
)


class TestBulkWrites(AbstractTestBulkWrites):
    inserts_together = False
    statements = staticmethod(TestBatchedWrites.statements)

    @staticmethod
    def delete_behind(info: Any, model: type, pk: int) -> Any:
        """Through the table, which the session's rows know nothing of."""
        table = model.__table__  # type: ignore[attr-defined]
        return info.context["session"].execute(delete(table).where(table.c.id == pk))

    @staticmethod
    @contextmanager
    def saving_its_own_way(model: type) -> Iterator[list[Any]]:
        """The mapper's own hook, which the session calls for each row it updates."""
        saved: list[Any] = []

        def before_update(mapper: Any, connection: Any, target: Any) -> None:
            saved.append(target.id)

        event.listen(model, "before_update", before_update)
        try:
            yield saved
        finally:
            event.remove(model, "before_update", before_update)

    listening_to_saves = saving_its_own_way
