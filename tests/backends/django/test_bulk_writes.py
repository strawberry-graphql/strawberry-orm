from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest import mock

from django.db.models import signals

from tests.abstract.bulk_writes import AbstractTestBulkWrites
from tests.backends.django.test_batched_writes import TestBatchedWrites
from tests.backends.django.test_write_path_authorization import writes  # noqa: F401


class TestBulkWrites(AbstractTestBulkWrites):
    statements = staticmethod(TestBatchedWrites.statements)

    @staticmethod
    def delete_behind(info: Any, model: type, pk: int) -> None:
        model._base_manager.filter(pk=pk)._raw_delete(using="default")

    @staticmethod
    @contextmanager
    def saving_its_own_way(model: type) -> Iterator[list[Any]]:
        saved: list[Any] = []
        original = model.save

        def save(self: Any, *args: Any, **kwargs: Any) -> None:
            saved.append(self.pk)
            original(self, *args, **kwargs)

        with mock.patch.object(model, "save", save):
            yield saved

    @staticmethod
    @contextmanager
    def listening_to_saves(model: type) -> Iterator[list[Any]]:
        saved: list[Any] = []

        def listener(sender: Any, instance: Any, **kwargs: Any) -> None:
            saved.append(instance.pk)

        signals.post_save.connect(listener, sender=model)
        try:
            yield saved
        finally:
            signals.post_save.disconnect(listener, sender=model)
