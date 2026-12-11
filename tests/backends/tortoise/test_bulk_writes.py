from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest import mock

from tortoise.models import Model
from tortoise.signals import Signals

from tests.abstract.bulk_writes import AbstractTestBulkWrites
from tests.backends.tortoise.test_batched_writes import TestBatchedWrites
from tests.backends.tortoise.test_write_path_authorization import writes  # noqa: F401


class TestBulkWrites(AbstractTestBulkWrites):
    inserts_together = False
    statements = staticmethod(TestBatchedWrites.statements)

    @staticmethod
    def delete_behind(info: Any, model: Any, pk: int) -> Any:
        return model.filter(id=pk).delete()

    @staticmethod
    @contextmanager
    def saving_its_own_way(model: Any) -> Iterator[list[Any]]:
        saved: list[Any] = []
        original = model.save

        async def save(self: Any, *args: Any, **kwargs: Any) -> None:
            saved.append(self.pk)
            await original(self, *args, **kwargs)

        with mock.patch.object(model, "save", save):
            yield saved

    @staticmethod
    @contextmanager
    def listening_to_saves(model: Any) -> Iterator[list[Any]]:
        saved: list[Any] = []

        async def listener(sender: Any, instance: Any, *args: Any) -> None:
            saved.append(instance.pk)

        model.register_listener(Signals.post_save, listener)
        try:
            yield saved
        finally:
            Model._listeners[Signals.post_save][model].remove(listener)
