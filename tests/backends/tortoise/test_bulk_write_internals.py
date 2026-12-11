"""Which of a write's Tortoise rows and links ``batch_writes`` writes together, and how."""

from contextlib import suppress
from types import SimpleNamespace
from typing import Any

from tortoise.transactions import in_transaction

from strawberry_orm import AbstractRepo
from strawberry_orm.backends import tortoise as backend
from strawberry_orm.backends._base import write_record
from tests.abstract.batched_writes import Edits
from tests.abstract.write_path_authorization import Blog
from tests.backends.tortoise.models import Comment, Tag
from tests.backends.tortoise.test_write_path_authorization import writes  # noqa: F401


def test_the_fields_unique_together_covers_are_unique():
    def field(**values: Any) -> Any:
        return SimpleNamespace(**{"generated": False, "unique": False, **values})

    fields_map = {
        "id": field(unique=True),
        "first": field(),
        "owner": field(source_field="owner_id"),
        "owner_id": field(),
        "code": field(unique=True),
    }
    meta = SimpleNamespace(
        fields_map=fields_map,
        fk_fields={"owner"},
        o2o_fields=set(),
        unique_together=(("first", "owner"),),
        fields_db_projection={name: name for name in fields_map if name != "owner"},
        pk_attr="id",
    )
    model = type("Named", (), {"_meta": meta})

    assert backend._unique_fields(model) == {"first", "owner_id", "code"}
    assert backend._unique_fields(model) is backend._unique_fields(model)
    assert backend._unique_fields(Tag) == {"name"}


class TestSavedTogether(Blog):
    async def test_one_row_as_two_objects_is_saved_in_turn(self, writes, blog):  # noqa: F811
        deferred = backend._DeferredWrites()
        bodies = []
        for body in ("first", "second"):
            row = await Comment.get(id=1)
            write_record(row, backend._columns)
            row.body = body
            await deferred.save(row, None)
            bodies.append((await Comment.get(id=1)).body)
        await deferred.flush()
        bodies.append((await Comment.get(id=1)).body)

        assert bodies == ["mine", "first", "second"]

    async def test_a_hooks_own_transaction_reads_what_was_put_off(self, writes, blog):  # noqa: F811
        seen: list[str] = []

        class Reading(AbstractRepo):
            async def can_update(self, instance, data, info):
                if instance.body == "loose":
                    async with in_transaction() as client:
                        row = await Comment.get(id=1).using_db(client)
                        seen.append(row.body)
                return True

        orm = writes.new_orm(batch_writes=True, repos={Comment: Reading})
        edits = Edits(orm, writes.m)
        payload = edits.post(
            comments=[edits.comment("mine", "mine!"), edits.comment("loose", "loose!")]
        )

        await writes.upsert(orm, payload)

        assert seen == ["mine!"]

    async def test_a_hooks_own_transaction_rolled_back_keeps_the_writes_rows(
        self,
        writes,  # noqa: F811
        blog,
    ):
        class RollingBack(AbstractRepo):
            async def can_update(self, instance, data, info):
                if instance.body == "loose":
                    with suppress(RuntimeError):
                        async with in_transaction() as client:
                            await Comment.get(id=1).using_db(client)
                            raise RuntimeError
                return True

        orm = writes.new_orm(batch_writes=True, repos={Comment: RollingBack})
        edits = Edits(orm, writes.m)
        payload = edits.post(
            comments=[edits.comment("mine", "mine!"), edits.comment("loose", "loose!")]
        )

        await writes.upsert(orm, payload)

        assert [(await Comment.get(id=pk)).body for pk in (1, 5)] == ["mine!", "loose!"]
