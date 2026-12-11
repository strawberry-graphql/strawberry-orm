"""Which of a write's Django rows and links ``batch_writes`` writes together, and how."""

from __future__ import annotations

from contextlib import suppress
from typing import Any
from unittest import mock

import pytest
from django.db import DatabaseError, connections, models
from django.db.models import UniqueConstraint, signals
from django.db.models.functions import Lower

from strawberry_orm import AbstractRepo
from strawberry_orm.backends import django as backend
from strawberry_orm.backends._base import inserts_only, write_record
from tests.abstract.batched_writes import Edits
from tests.abstract.write_path_authorization import Blog
from tests.backends.django.models import Comment, Post, Tag
from tests.backends.django.test_write_path_authorization import (  # noqa: F401
    _on_db_thread,
    writes,
)
from tests.backends.django.test_write_path_concurrent_changes import (
    MODELS as DOCS,
)
from tests.backends.django.test_write_path_concurrent_changes import _create_tables


class BwNamed(models.Model):
    first = models.CharField(max_length=10)
    last = models.CharField(max_length=10)

    class Meta:
        app_label = "testapp"
        managed = False
        unique_together = [("first", "last")]


class BwCoded(models.Model):
    code = models.CharField(max_length=10)

    class Meta:
        app_label = "testapp"
        managed = False
        constraints = [UniqueConstraint(fields=["code"], name="bw_coded_code")]


class BwLowered(models.Model):
    code = models.CharField(max_length=10)

    class Meta:
        app_label = "testapp"
        managed = False
        constraints = [UniqueConstraint(Lower("code"), name="bw_lowered_code")]


class BwCreating(models.Manager):
    def create(self, **kwargs: Any) -> Any:  # pragma: no cover - never called
        return super().create(**kwargs)


class BwOwnCreate(models.Model):
    objects = BwCreating()

    class Meta:
        app_label = "testapp"
        managed = False


class BwInserting(models.QuerySet):
    def bulk_create(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        return super().bulk_create(*args, **kwargs)


class BwOwnBulkCreate(models.Model):
    objects = models.Manager.from_queryset(BwInserting)()

    class Meta:
        app_label = "testapp"
        managed = False


class BwNoObjects(models.Model):
    rows = models.Manager()

    class Meta:
        app_label = "testapp"
        managed = False


class BwSaving(models.Model):
    def save(self, *args: Any, **kwargs: Any) -> None:  # pragma: no cover
        super().save(*args, **kwargs)

    class Meta:
        app_label = "testapp"
        managed = False


def test_the_columns_a_unique_constraint_covers():
    assert backend._unique_columns(BwNamed) == {"first", "last"}
    assert backend._unique_columns(BwCoded) == {"code"}
    assert backend._unique_columns(Tag) == {"name"}
    assert backend._unique_columns(Comment) == frozenset()


def test_a_constraint_on_an_expression_takes_any_save_for_unique():
    assert backend._unique_columns(BwLowered) is None
    assert backend._takes_unique(BwLowered(code="a"), backend._DeferredWrites())


def test_rows_saved_their_own_way_are_not_saved_together():
    assert backend._bulk_writable(Comment)
    assert not backend._bulk_writable(BwSaving)
    assert not backend._bulk_writable(DOCS.SealedDoc)

    def listener(**kwargs: Any) -> None:  # pragma: no cover - never sent
        pass

    signals.pre_save.connect(listener, sender=Comment)
    try:
        assert not backend._bulk_writable(Comment)
    finally:
        signals.pre_save.disconnect(listener, sender=Comment)


def test_rows_created_their_own_way_are_not_inserted_together():
    assert backend._bulk_creatable(Tag)
    assert not backend._bulk_creatable(BwOwnCreate)
    assert not backend._bulk_creatable(BwOwnBulkCreate)
    assert not backend._bulk_creatable(BwNoObjects)
    assert not backend._bulk_creatable(BwSaving)
    features = connections["default"].features
    with mock.patch.object(type(features), "can_return_rows_from_bulk_insert", False):
        assert not backend._bulk_creatable(Tag)


@pytest.mark.parametrize(
    ("sql", "only"),
    [
        ('INSERT INTO "tag" ("name") VALUES (%s) RETURNING "tag"."id"', True),
        ('  insert or ignore into "post_tags" VALUES (%s, %s)', True),
        ('INSERT INTO "p_t" VALUES (%s, %s) ON CONFLICT DO NOTHING', True),
        ('INSERT INTO "tag" SELECT * FROM "old"', False),
        (
            'INSERT INTO "tag" VALUES (%s) ON CONFLICT ("name") DO UPDATE SET n = 1',
            False,
        ),
        ("INSERT INTO tag VALUES (%s) ON DUPLICATE KEY UPDATE n = 1", False),
        ('INSERT OR REPLACE INTO "tag" VALUES (%s)', False),
        ('UPDATE "tag" SET "name" = %s', False),
        ("SAVEPOINT s1", False),
        (None, False),
    ],
)
def test_what_was_put_off_waits_only_past_an_insert_of_new_rows(sql, only):
    assert inserts_only(sql) is only


class TestSavedTogether(Blog):
    async def test_alike_rows_are_stamped_and_refused_if_one_is_gone(self, writes):  # noqa: F811
        Owner, Doc = DOCS.Owner, DOCS.Doc

        def run() -> tuple[list[Any], Any]:
            _create_tables()
            owner = Owner._base_manager.create(name="o")
            made = [
                Doc._base_manager.create(title=f"d{n}", owner=owner) for n in range(3)
            ]
            stamped = [doc.edited_at for doc in made]
            try:
                rows = [Doc._base_manager.get(pk=doc.pk) for doc in made]
                for row in rows:
                    write_record(row, backend._columns)
                    row.title += "!"
                backend._save_together(rows)
                saved = [
                    (row.title, row.edited_at > stamp)
                    for row, stamp in zip(
                        Doc._base_manager.filter(pk__in=[d.pk for d in made]).order_by(
                            "pk"
                        ),
                        stamped,
                        strict=True,
                    )
                ]
                Doc._base_manager.filter(pk=made[0].pk).delete()
                for row in rows:
                    row.title += "!"
                try:
                    backend._save_together(rows)
                except DatabaseError as error:
                    return saved, error
                return saved, None  # pragma: no cover - the test fails
            finally:
                Doc._base_manager.filter(owner=owner).delete()
                owner.delete()

        saved, refused = await _on_db_thread(run)

        assert saved == [("d0!", True), ("d1!", True), ("d2!", True)]
        assert isinstance(refused, DatabaseError)

    async def test_one_row_as_two_objects_is_saved_in_turn(self, writes, blog):  # noqa: F811
        def run() -> list[str]:
            deferred = backend._DeferredWrites()
            first, second = (Comment.objects.get(pk=1) for _ in range(2))
            bodies = []
            for row, body in ((first, "first"), (second, "second")):
                write_record(row, backend._columns)
                row.body = body
                deferred.save(row)
                bodies.append(Comment.objects.get(pk=1).body)
            deferred.flush()
            bodies.append(Comment.objects.get(pk=1).body)
            return bodies

        assert await _on_db_thread(run) == ["mine", "first", "second"]

    async def test_links_a_receiver_hears_are_added_each(self, writes, blog):  # noqa: F811
        heard: list[Any] = []

        def listener(action: str, pk_set: Any, **kwargs: Any) -> None:
            if action == "post_add":
                heard.append(sorted(pk_set))

        orm = writes.new_orm(batch_writes=True)
        edits = Edits(orm, writes.m)
        payload = edits.post(tags=[edits.new_tag("a"), edits.new_tag("b")])
        signals.m2m_changed.connect(listener, sender=Post.tags.through)
        try:
            await writes.upsert(orm, payload)
        finally:
            signals.m2m_changed.disconnect(listener, sender=Post.tags.through)

        tags = {row.name: row.id for row in await writes.rows(Tag)}
        assert heard == [[tags["a"]], [tags["b"]]]

    async def test_a_hooks_own_savepoint_rolled_back_keeps_the_writes_rows(
        self,
        writes,  # noqa: F811
        blog,
    ):
        from django.db import transaction

        class RollingBack(AbstractRepo):
            def can_update(self, instance, data, info):
                if instance.body == "loose":
                    with suppress(RuntimeError), transaction.atomic():
                        Comment.objects.get(pk=1)
                        raise RuntimeError
                return True

        orm = writes.new_orm(batch_writes=True, repos={Comment: RollingBack})
        edits = Edits(orm, writes.m)
        payload = edits.post(
            comments=[edits.comment("mine", "mine!"), edits.comment("loose", "loose!")]
        )

        await writes.upsert(orm, payload)

        bodies = {row.id: row.body for row in await writes.rows(Comment)}
        assert (bodies[1], bodies[5]) == ("mine!", "loose!")
