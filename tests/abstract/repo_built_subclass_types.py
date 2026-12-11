"""Types built from the repos of a model and its subclass hold a row to both.

A row of a subclass is a row of its base too. Read through the subclass's
type it is held to the scope of each model whose table holds it, and a write
to each one's repo, so with the types built from those repos the two agree.
Read through the base's type, a subclass row comes back as a base row, held
to the base's scope alone; a write through the base still finds the row's
subclass and asks its repo, so it changes no more than the read shows.

Each backend whose subclasses share their base's table supplies the
``writes`` fixture of
:mod:`tests.abstract.write_path_subclass_rows`.
"""

from contextlib import suppress
from typing import Any

import pytest
import strawberry

from strawberry_orm import UpsertNotFoundError, UpsertValidationError
from strawberry_orm.types import auto
from tests.abstract.write_path_authorization import member
from tests.abstract.write_path_subclass_rows import (
    SEALED_VISIBLE,
    AbstractTestSubclassRowsReadAsTheBase,
)

#: The docs the base's repo shows: all but doc 5, the sealed and public one.
DOC_VISIBLE = [1, 2, 3, 4, 6]


def showing(writes: Any, model: type, visible: list[int]) -> type:
    from strawberry_orm import AbstractRepo

    class Showing(AbstractRepo[model]):  # type: ignore[valid-type]
        def scope_query(self, query, info):
            return writes.only(query, self.model, visible)

    Showing.__name__ = f"{model.__name__}Repo"
    return Showing


class AbstractTestRepoBuiltSubclassTypes:
    docs = AbstractTestSubclassRowsReadAsTheBase.docs

    @pytest.fixture
    def orm(self, writes):
        return writes.new_orm()

    @pytest.fixture
    def types(self, writes, orm):
        m = writes.m

        @orm.type(showing(writes, m.Doc, DOC_VISIBLE), name="RepoDoc")
        class RepoDoc:
            id: auto
            title: auto

        @orm.type(showing(writes, m.SealedDoc, SEALED_VISIBLE), name="RepoSealedDoc")
        class RepoSealedDoc:
            id: auto
            title: auto

        return {"Doc": RepoDoc, "SealedDoc": RepoSealedDoc}

    @staticmethod
    async def read(writes: Any, orm: Any, row_type: type) -> set[int]:
        @strawberry.type
        class Query:
            rows: list[row_type] = orm.field.eager()  # type: ignore[valid-type]

        result = await writes.execute(orm.schema(query=Query), "{ rows { id } }")
        assert result.errors is None, result.errors
        return {int(row["id"]) for row in result.data["rows"]}

    @staticmethod
    async def written(writes: Any, orm: Any, model: type) -> set[int]:
        upsert = orm.mutations.upsert_node_input(
            model=model,
            project={
                "_meta": {
                    "update": ["title"],
                    "upsert": {"where": ["id"], "onMatch": "UPDATE"},
                }
            },
            name=f"Edit{model.__name__}",
        )
        for pk in range(1, 7):
            with suppress(UpsertNotFoundError, UpsertValidationError):
                await writes.upsert(
                    orm,
                    upsert(
                        where=member(upsert, "where")(id=str(pk)),
                        update=member(upsert, "update")(title="edited"),
                    ),
                )
        return {
            row.id for row in await writes.rows(writes.m.Doc) if row.title == "edited"
        }

    async def test_through_the_subclass_reads_and_writes_agree(
        self, writes, docs, orm, types
    ):
        read = await self.read(writes, orm, types["SealedDoc"])
        written = await self.written(writes, orm, writes.m.SealedDoc)

        assert read == written == {3, 6}, (read, written)

    async def test_through_the_base_a_write_is_held_to_the_subclass_as_well(
        self, writes, docs, orm, types
    ):
        """Read through the base, sealed doc 2 is a plain doc the base's scope shows.

        Nothing in a base row says it is sealed, so the sealed scope is not
        the read's to apply (only a polymorphic load hands the row back as
        the subclass). A write looks for it in the subclass's table and asks
        the sealed repo too, so it can change no more than the read shows.
        """
        read = await self.read(writes, orm, types["Doc"])
        written = await self.written(writes, orm, writes.m.Doc)

        assert read == {1, 2, 3, 4, 6}, read
        assert written == {1, 3, 4, 6}, written
