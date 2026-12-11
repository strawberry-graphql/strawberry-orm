"""``batch_writes=True`` reads a list's rows together, and writes what it wrote before.

With batching on, the rows a list of nested items looks up (the rows its
upserts match and the rows its items name by key) are read before its first
item is written, one statement for each model and set of fields, under the
same scopes. Each case here runs with batching off and on and expects the
same outcome from both: the rows the database ends up holding, the repo hooks
called and in what order, and the error a refused write raises.

The cases that could tell them apart are those where an item's write changes
what a later item's lookup finds: a rename onto another item's key, a hook
rewriting a created row, the same key twice, and keys one collation takes for
the same.

Each backend supplies a ``writes`` fixture
(:class:`~tests.abstract.write_path_authorization.WriteDb`) and, on the test
class, ``statements(writes)``: an async context manager counting the
statements the database runs in it.
"""

from typing import Any

import pytest

from strawberry_orm import AbstractRepo, UpsertNotFoundError, UpsertValidationError
from tests.abstract.write_path_authorization import Blog, item, label, member

BATCH = [pytest.param(False, id="per-row"), pytest.param(True, id="batched")]

PROJECT = {
    "_meta": {
        "update": ["title"],
        "upsert": {"where": ["title"], "onMatch": "UPDATE"},
    },
    "comments": {
        "_meta": {
            "update": ["body"],
            "upsert": {"where": ["body"], "onMatch": "UPDATE"},
        },
        "author": {"_meta": {"update": ["name"]}},
    },
    "tags": {
        "_meta": {
            "create": ["name"],
            "upsert": {"where": ["name"], "onMatch": "IGNORE"},
        }
    },
}


def recorder(calls: list[tuple[Any, ...]], **extra: Any) -> type:
    """A repo recording each check and hook, with *extra* members of its own."""

    class Recording(AbstractRepo):
        def can_create(self, data, info):
            calls.append(("can_create", self.model.__name__, _named(data)))
            return True

        def can_update(self, instance, data, info):
            calls.append(("can_update", label(instance), sorted(data)))
            return True

        def can_upsert(self, instance, info):
            calls.append(("can_upsert", label(instance)))
            return True

        def can_link(self, parent, field, instance, info):
            calls.append(("can_link", label(parent), field, label(instance)))
            return True

        def can_delete(self, instance, info):
            calls.append(("can_delete", label(instance)))
            return True

        def on_match(self, instance, info):
            calls.append(("on_match", label(instance)))

        def on_after_create(self, instance, info):
            calls.append(("on_after_create", label(instance)))

        def on_after_update(self, instance, info):
            calls.append(("on_after_update", label(instance)))

    for name, value in extra.items():
        setattr(Recording, name, value)
    return Recording


def _on_tags(call: tuple[Any, ...]) -> bool:
    return "tags" in call or "Tag" in call or call[1] in {"python", "rust", "new"}


def _named(data: dict[str, Any]) -> Any:
    return data.get("name", data.get("body", sorted(data)))


#: :data:`PROJECT`, its comments' upserts looking their rows up by key.
BY_KEY = {
    **PROJECT,
    "comments": {
        "_meta": {
            "update": ["body"],
            "upsert": {"where": ["id"], "onMatch": "UPDATE"},
        }
    },
}


class Edits:
    """The post upsert of *project*, and the items its lists take."""

    def __init__(
        self, orm: Any, m: Any, project: Any = PROJECT, name: str = "BatchedPost"
    ) -> None:
        self.upsert = orm.mutations.upsert_node_input(
            model=m.Post, project=project, name=name
        )
        self.comment_item = member(self.upsert, "update", "comments")
        self.tag_item = member(self.upsert, "update", "tags")

    def comment(self, body: str, to: str, **update: Any) -> Any:
        upsert = member(self.comment_item, "upsert")
        return self.comment_item(
            upsert=upsert(
                where=member(upsert, "where")(body=body),
                update=member(upsert, "update")(body=to, **update),
            )
        )

    def comment_numbered(self, pk: str, to: str) -> Any:
        """The comment whose key is *pk*, as an upsert's ``where`` finds it."""
        upsert = member(self.comment_item, "upsert")
        return self.comment_item(
            upsert=upsert(
                where=member(upsert, "where")(id=pk),
                update=member(upsert, "update")(body=to),
            )
        )

    def author(self, pk: str, name: str) -> Any:
        """A comment's ``author``, renamed: the user *pk*."""
        upsert = member(self.comment_item, "upsert")
        link = member(upsert, "update", "author")
        return link(update=member(link, "update")(id=pk, name=name))

    def comment_by_id(self, pk: str, body: str) -> Any:
        return self.comment_item(
            update=member(self.comment_item, "update")(id=pk, body=body)
        )

    def new_tag(self, name: str) -> Any:
        return self.tag_item(create=member(self.tag_item, "create")(name=name))

    def tag(self, name: str) -> Any:
        upsert = member(self.tag_item, "upsert")
        return self.tag_item(
            upsert=upsert(
                where=member(upsert, "where")(name=name),
                create=member(upsert, "create")(name=name),
            )
        )

    def post(self, title: str = "Hello", **lists: Any) -> Any:
        return self.upsert(
            where=member(self.upsert, "where")(title=title),
            update=member(self.upsert, "update")(**lists),
        )


class AbstractTestBatchedWrites(Blog):
    @staticmethod
    async def state(writes: Any, blog: Any) -> Any:
        m = writes.m
        return {
            "comments": [
                (row.id, row.body, row.post_id) for row in await writes.rows(m.Comment)
            ],
            "tags": [row.name for row in await writes.rows(m.Tag)],
            "hello": sorted(
                row.name for row in await writes.related(blog.hello, "tags")
            ),
        }

    @staticmethod
    async def attempt(writes: Any, call: Any) -> Any:
        """What *call*, a write, raised, as its type and message; ``None`` if nothing."""
        try:
            await call
        except (UpsertNotFoundError, UpsertValidationError, ValueError) as error:
            return type(error).__name__, str(error)
        return None

    @pytest.mark.parametrize("batch", BATCH)
    async def test_matches_and_creates(self, writes, blog, batch):
        calls: list[tuple[Any, ...]] = []
        m = writes.m
        repo = recorder(calls)
        orm = writes.new_orm(batch_writes=batch, repos={m.Comment: repo, m.Tag: repo})
        edits = Edits(orm, m)
        payload = edits.post(
            comments=[
                edits.comment("mine", "mine!"),
                edits.comment("loose", "loose!"),
                edits.comment("reply", "reply!"),
            ],
            tags=[edits.tag("python"), edits.tag("rust"), edits.tag("new")],
        )

        assert await self.attempt(writes, writes.upsert(orm, payload)) is None
        assert await self.state(writes, blog) == {
            "comments": [
                (1, "mine!", 1),
                (2, "theirs", 2),
                (3, "reply!", 1),
                (4, "their reply", 2),
                (5, "loose!", 1),
            ],
            "tags": ["python", "rust", "go", "new"],
            "hello": ["go", "new", "python", "rust"],
        }
        # Each list's items are checked in order and its after-hooks run last;
        # which list a backend writes first is its own.
        checks = [call for call in calls if not call[0].startswith("on_after")]
        assert [call for call in checks if _on_tags(call)] == [
            ("can_upsert", "python"),
            ("on_match", "python"),
            ("can_link", "Hello", "tags", "python"),
            ("can_upsert", "rust"),
            ("on_match", "rust"),
            ("can_link", "Hello", "tags", "rust"),
            ("can_create", "Tag", "new"),
            ("can_link", "Hello", "tags", "new"),
        ]
        assert [call for call in checks if not _on_tags(call)] == [
            ("can_upsert", "mine"),
            ("on_match", "mine"),
            ("can_update", "mine", ["body"]),
            ("can_link", "Hello", "comments", "mine!"),
            ("can_upsert", "loose"),
            ("on_match", "loose"),
            ("can_update", "loose", ["body"]),
            ("can_link", "Hello", "comments", "loose!"),
            ("can_upsert", "reply"),
            ("on_match", "reply"),
            ("can_update", "reply", ["body"]),
            ("can_link", "Hello", "comments", "reply!"),
        ]
        after = calls[len(checks) :]
        assert [call for call in after if not _on_tags(call)] == [
            ("on_after_update", "mine!"),
            ("on_after_update", "loose!"),
            ("on_after_update", "reply!"),
        ]
        assert [call for call in after if _on_tags(call)] == [
            ("on_after_create", "new")
        ]

    @pytest.mark.parametrize("batch", BATCH)
    async def test_a_later_item_matches_a_row_an_earlier_one_renamed(
        self, writes, blog, batch
    ):
        orm = writes.new_orm(batch_writes=batch)
        edits = Edits(orm, writes.m)
        payload = edits.post(
            comments=[
                edits.comment("mine", "renamed"),
                edits.comment("renamed", "again"),
                edits.comment("loose", "loose!"),
            ]
        )

        assert await self.attempt(writes, writes.upsert(orm, payload)) is None
        assert (await self.state(writes, blog))["comments"] == [
            (1, "again", 1),
            (2, "theirs", 2),
            (3, "reply", 1),
            (4, "their reply", 2),
            (5, "loose!", 1),
        ]

    @pytest.mark.parametrize("batch", BATCH)
    async def test_a_rename_onto_another_rows_key_makes_it_ambiguous(
        self, writes, blog, batch
    ):
        orm = writes.new_orm(batch_writes=batch)
        edits = Edits(orm, writes.m)
        before = await self.state(writes, blog)
        payload = edits.post(
            comments=[edits.comment("mine", "loose"), edits.comment("loose", "x")]
        )

        refused = await self.attempt(writes, writes.upsert(orm, payload))

        assert refused is not None and "matches more than one" in refused[1], refused
        assert await self.state(writes, blog) == before

    @pytest.mark.parametrize("batch", BATCH)
    async def test_a_later_item_matches_a_row_a_hook_rewrote(self, writes, blog, batch):
        """Read before the row was made, its lookup is made again."""

        def made(self, data, info):
            return {**data, "name": f"{data['name']}-made"}

        orm = writes.new_orm(
            batch_writes=batch,
            repos={writes.m.Tag: recorder([], on_before_create=made)},
        )
        edits = Edits(orm, writes.m)
        payload = edits.post(
            tags=[edits.tag("fresh"), edits.tag("fresh-made"), edits.tag("rust")]
        )

        assert await self.attempt(writes, writes.upsert(orm, payload)) is None
        state = await self.state(writes, blog)
        assert state["tags"] == ["python", "rust", "go", "fresh-made"]
        assert state["hello"] == ["fresh-made", "go", "python", "rust"]

    @pytest.mark.parametrize("batch", BATCH)
    async def test_the_same_key_twice(self, writes, blog, batch):
        calls: list[tuple[Any, ...]] = []
        orm = writes.new_orm(batch_writes=batch, repos={writes.m.Tag: recorder(calls)})
        edits = Edits(orm, writes.m)
        payload = edits.post(
            tags=[edits.tag("fresh"), edits.tag("go"), edits.tag("fresh")]
        )

        assert await self.attempt(writes, writes.upsert(orm, payload)) is None
        state = await self.state(writes, blog)
        assert state["tags"] == ["python", "rust", "go", "fresh"]
        assert state["hello"] == ["fresh", "go", "python"]
        assert [call[0] for call in calls if call[0] != "can_link"] == [
            "can_create",
            "can_upsert",
            "on_match",
            "can_upsert",
            "on_match",
            "on_after_create",
        ]

    @pytest.mark.parametrize("batch", BATCH)
    async def test_keys_a_collation_may_take_for_the_same(self, writes, blog, batch):
        """Told apart by the database, so each is looked up on its own."""
        orm = writes.new_orm(batch_writes=batch)
        edits = Edits(orm, writes.m)
        payload = edits.post(tags=[edits.tag("Go"), edits.tag("go")])

        assert await self.attempt(writes, writes.upsert(orm, payload)) is None
        state = await self.state(writes, blog)
        assert state["tags"] == ["python", "rust", "go", "Go"]
        assert state["hello"] == ["Go", "go", "python"]

    @pytest.mark.parametrize("batch", BATCH)
    async def test_a_row_the_scope_hides_is_not_matched(self, writes, blog, batch):
        from tests.abstract.write_path_authorization import scoped_repo

        orm = writes.new_orm(
            batch_writes=batch, repos={writes.m.Tag: scoped_repo(writes, [1, 2])}
        )
        edits = Edits(orm, writes.m)
        before = await self.state(writes, blog)
        payload = edits.post(tags=[edits.tag("python"), edits.tag("go")])

        refused = await self.attempt(writes, writes.upsert(orm, payload))

        # Hidden, go is created again, which its unique name refuses.
        assert refused == ("ValueError", "The database refused the write"), refused
        assert await self.state(writes, blog) == before

    @pytest.mark.parametrize("batch", BATCH)
    async def test_rows_an_override_finds_are_read_again_through_the_scope(
        self, writes, blog, batch
    ):
        from tests.abstract.write_path_authorization import scoped_repo

        every_tag = {row.name: row for row in await writes.rows(writes.m.Tag)}
        asked: list[list[str]] = []

        def find_many_for_upsert(self, model, lookups, info):
            asked.append([lookup["name"] for lookup in lookups])
            return [
                [every_tag[lookup["name"]]] if lookup["name"] in every_tag else []
                for lookup in lookups
            ]

        repo = scoped_repo(writes, [1, 2])
        repo.find_many_for_upsert = find_many_for_upsert
        orm = writes.new_orm(batch_writes=batch, repos={writes.m.Tag: repo})
        edits = Edits(orm, writes.m)
        before = await self.state(writes, blog)
        payload = edits.post(tags=[edits.tag("python"), edits.tag("go")])

        refused = await self.attempt(writes, writes.upsert(orm, payload))

        assert refused == ("ValueError", "The database refused the write"), refused
        assert await self.state(writes, blog) == before
        assert asked == ([["python", "go"]] if batch else [])

    @pytest.mark.parametrize("batch", BATCH)
    async def test_a_per_row_lookup_override_keeps_its_order(self, writes, blog, batch):
        calls: list[tuple[Any, ...]] = []

        def find_for_upsert(self, model, query, info):
            calls.append(("find_for_upsert", query["name"]))
            return AbstractRepo.find_for_upsert(self, model, query, info)

        async def find_for_upsert_async(self, model, query, info):
            calls.append(("find_for_upsert", query["name"]))
            return await AbstractRepo.find_for_upsert_async(self, model, query, info)

        if writes.async_hooks:
            repo = recorder(calls, find_for_upsert_async=find_for_upsert_async)
        else:
            repo = recorder(calls, find_for_upsert=find_for_upsert)
        orm = writes.new_orm(batch_writes=batch, repos={writes.m.Tag: repo})
        edits = Edits(orm, writes.m)
        payload = edits.post(tags=[edits.tag("python"), edits.tag("rust")])

        assert await self.attempt(writes, writes.upsert(orm, payload)) is None
        assert [call[:2] for call in calls if call[0] != "can_link"] == [
            ("find_for_upsert", "python"),
            ("can_upsert", "python"),
            ("on_match", "python"),
            ("find_for_upsert", "rust"),
            ("can_upsert", "rust"),
            ("on_match", "rust"),
        ]

    @pytest.mark.parametrize("batch", BATCH)
    async def test_a_ref_list_reads_the_rows_it_names_together(
        self, writes, blog, batch
    ):
        from tests.abstract.write_path_authorization import CommentUpdate

        read: list[list[int]] = []

        def _get_many(self, model, pks, info):
            read.append(sorted(pks))
            return AbstractRepo._get_many(self, model, pks, info)

        async def _get_many_async(self, model, pks, info):
            read.append(sorted(pks))
            return await AbstractRepo._get_many_async(self, model, pks, info)

        calls: list[tuple[Any, ...]] = []
        # Where hooks may be async, the async one; each calls the other's default.
        if writes.async_hooks:
            repo = recorder(calls, _get_many_async=_get_many_async)
        else:
            repo = recorder(calls, _get_many=_get_many)
        orm = writes.new_orm(batch_writes=batch, repos={writes.m.Comment: repo})
        ref = orm.ref(writes.m.Comment, update=CommentUpdate, delete=True)

        await writes.refs(
            orm,
            blog.hello,
            "comments",
            [
                item(ref, "update", id="1", body="mine!"),
                item(ref, "delete", id="5"),
                item(ref, "update", id="3", body="reply!"),
            ],
        )

        assert (await self.state(writes, blog))["comments"] == [
            (1, "mine!", 1),
            (2, "theirs", 2),
            (3, "reply!", 1),
            (4, "their reply", 2),
        ]
        assert [call[0] for call in calls if call[0] != "can_link"] == [
            "can_update",
            "can_delete",
            "can_update",
            "on_after_update",
            "on_after_update",
        ]
        assert read == ([[1, 3, 5]] if batch else [])

    @pytest.mark.parametrize("batch", BATCH)
    async def test_a_missing_row_is_refused_alike(self, writes, blog, batch):
        from tests.abstract.write_path_authorization import CommentUpdate

        orm = writes.new_orm(batch_writes=batch)
        ref = orm.ref(writes.m.Comment, update=CommentUpdate, delete=True)
        before = await self.state(writes, blog)

        refused = await self.attempt(
            writes,
            writes.refs(
                orm,
                blog.hello,
                "comments",
                [item(ref, "update", id="1", body="x"), item(ref, "delete", id="2")],
            ),
        )

        assert refused == ("UpsertNotFoundError", "No row 2 in comments"), refused
        assert await self.state(writes, blog) == before

    async def test_a_list_takes_fewer_statements(self, writes, blog):
        """Each list's lookups are one statement; the per-row path makes one each."""
        m = writes.m
        bodies = [f"c{index}" for index in range(12)]
        for index, body in enumerate(bodies, start=10):
            await writes.create(
                m.Comment, id=index, body=body, post=blog.hello, author=blog.alice
            )
        counts = {}
        for batch, (old, new) in ((False, ("", "-")), (True, ("-", "+"))):
            orm = writes.new_orm(batch_writes=batch)
            edits = Edits(orm, m)
            payload = edits.post(
                comments=[edits.comment(body + old, body + new) for body in bodies]
            )
            async with self.statements(writes) as counted:
                assert await self.attempt(writes, writes.upsert(orm, payload)) is None
            counts[batch] = counted["n"]

        assert counts[True] <= counts[False] - (len(bodies) - 1), counts
        assert [row.body for row in await writes.rows(m.Comment)][5:] == [
            f"{body}+" for body in bodies
        ]

    @pytest.mark.parametrize("batch", BATCH)
    async def test_a_later_item_matches_a_row_an_earlier_one_moved_in(
        self, writes, blog, batch
    ):
        """Moving theirs onto Hello points its key here: read before, it is read again."""
        orm = writes.new_orm(batch_writes=batch)
        edits = Edits(orm, writes.m)
        payload = edits.post(
            comments=[
                edits.comment_by_id("2", "theirs"),
                edits.comment("theirs", "theirs!"),
                edits.comment("mine", "mine!"),
            ],
            tags=[edits.new_tag("made"), edits.tag("python")],
        )

        assert await self.attempt(writes, writes.upsert(orm, payload)) is None
        state = await self.state(writes, blog)
        assert state["comments"] == [
            (1, "mine!", 1),
            (2, "theirs!", 1),
            (3, "reply", 1),
            (4, "their reply", 2),
            (5, "loose", 1),
        ]
        assert state["hello"] == ["go", "made", "python"]

    @pytest.mark.parametrize("batch", BATCH)
    async def test_upserts_looking_rows_up_by_key(self, writes, blog, batch):
        """Other's comment is not Hello's, so its upsert finds no row."""
        orm = writes.new_orm(batch_writes=batch)
        edits = Edits(orm, writes.m, BY_KEY, "BatchedPostByKey")
        before = await self.state(writes, blog)
        numbered = [
            edits.comment_numbered("1", "mine!"),
            edits.comment_numbered("5", "x"),
        ]

        assert (
            await self.attempt(
                writes, writes.upsert(orm, edits.post(comments=numbered))
            )
            is None
        )
        refused = await self.attempt(
            writes,
            writes.upsert(
                orm, edits.post(comments=[*numbered, edits.comment_numbered("2", "y")])
            ),
        )

        assert refused is not None and refused[0] == "UpsertNotFoundError", refused
        assert "'id': '2'" in refused[1] or "'id': 2" in refused[1], refused
        comments = before["comments"]
        assert (await self.state(writes, blog))["comments"] == [
            (1, "mine!", 1),
            *comments[1:4],
            (5, "x", 1),
        ]

    @pytest.mark.parametrize("batch", BATCH)
    async def test_a_ref_lists_upserts(self, writes, blog, batch):
        orm = writes.new_orm(batch_writes=batch)
        edits = Edits(orm, writes.m)

        await writes.refs(
            orm,
            blog.hello,
            "tags",
            [edits.tag("python"), edits.tag("rust"), edits.tag("new")],
        )

        state = await self.state(writes, blog)
        assert state["tags"] == ["python", "rust", "go", "new"]
        assert state["hello"] == ["go", "new", "python", "rust"]

    @pytest.mark.parametrize("batch", BATCH)
    async def test_a_nested_write_to_another_table_keeps_the_lists_rows(
        self, writes, blog, batch
    ):
        orm = writes.new_orm(batch_writes=batch)
        edits = Edits(orm, writes.m)
        payload = edits.post(
            comments=[
                edits.comment("mine", "mine!", author=edits.author("1", "Alicia")),
                edits.comment("loose", "loose!"),
            ]
        )

        assert await self.attempt(writes, writes.upsert(orm, payload)) is None
        assert (await self.state(writes, blog))["comments"][::4] == [
            (1, "mine!", 1),
            (5, "loose!", 1),
        ]
        assert (await writes.reload(blog.alice)).name == "Alicia"

    @pytest.mark.parametrize("batch", BATCH)
    async def test_a_lookup_matching_many_rows_is_refused_alike(
        self, writes, blog, batch
    ):
        """Its rows fill the batch's limit, so each lookup is made on its own."""
        m = writes.m
        for pk in range(10, 15):
            await writes.create(
                m.Comment, id=pk, body="dup", post=blog.hello, author=blog.alice
            )
        orm = writes.new_orm(batch_writes=batch)
        edits = Edits(orm, m)
        before = await self.state(writes, blog)
        payload = edits.post(
            comments=[edits.comment("mine", "mine!"), edits.comment("dup", "x")]
        )

        refused = await self.attempt(writes, writes.upsert(orm, payload))

        assert refused is not None and "matches more than one" in refused[1], refused
        assert await self.state(writes, blog) == before

    @pytest.mark.parametrize("batch", BATCH)
    async def test_an_id_no_row_can_have_is_refused_alike(self, writes, blog, batch):
        from tests.abstract.write_path_authorization import CommentUpdate

        orm = writes.new_orm(batch_writes=batch)
        ref = orm.ref(writes.m.Comment, update=CommentUpdate, delete=True)
        before = await self.state(writes, blog)

        refused = await self.attempt(
            writes,
            writes.refs(
                orm,
                blog.hello,
                "comments",
                [
                    item(ref, "update", id="1", body="x"),
                    item(ref, "update", id="3", body="y"),
                    item(ref, "update", id="nope", body="z"),
                ],
            ),
        )

        assert refused is not None and refused[0] == "UpsertValidationError", refused
        assert "nope" in refused[1], refused
        assert await self.state(writes, blog) == before

    @pytest.mark.parametrize("batch", BATCH)
    async def test_a_per_row_get_override_keeps_its_order(self, writes, blog, batch):
        from tests.abstract.write_path_authorization import CommentUpdate

        calls: list[tuple[Any, ...]] = []

        def _get(self, model, pk, info):
            calls.append(("_get", pk))
            return AbstractRepo._get(self, model, pk, info)

        async def _get_async(self, model, pk, info):
            calls.append(("_get", pk))
            return await AbstractRepo._get_async(self, model, pk, info)

        if writes.async_hooks:
            repo = recorder(calls, _get_async=_get_async)
        else:
            repo = recorder(calls, _get=_get)
        orm = writes.new_orm(batch_writes=batch, repos={writes.m.Comment: repo})
        ref = orm.ref(writes.m.Comment, update=CommentUpdate, delete=True)

        await writes.refs(
            orm,
            blog.hello,
            "comments",
            [
                item(ref, "update", id="1", body="mine!"),
                item(ref, "update", id="3", body="reply!"),
            ],
        )

        assert [call[:2] for call in calls if call[0] in ("_get", "can_update")] == [
            ("_get", 1),
            ("can_update", "mine"),
            ("_get", 3),
            ("can_update", "reply"),
        ]

    async def test_an_async_find_many_override_is_refused_by_a_sync_write(
        self, writes, blog
    ):
        if writes.async_hooks or not getattr(writes, "sync", True):
            pytest.skip("Only a sync write refuses an async hook")

        async def find_many_for_upsert(self, model, lookups, info):
            return [[] for _lookup in lookups]  # pragma: no cover - never awaited

        repo = recorder([], find_many_for_upsert=find_many_for_upsert)
        orm = writes.new_orm(batch_writes=True, repos={writes.m.Tag: repo})
        edits = Edits(orm, writes.m)
        before = await self.state(writes, blog)
        payload = edits.post(tags=[edits.tag("python"), edits.tag("go")])

        with pytest.raises(TypeError, match="returned an awaitable"):
            await writes.upsert(orm, payload)
        assert await self.state(writes, blog) == before

    async def test_a_write_carrying_too_many_items_is_refused(self, writes, blog):
        orm = writes.new_orm(max_write_items=3)
        edits = Edits(orm, writes.m)
        before = await self.state(writes, blog)
        payload = edits.post(
            comments=[edits.comment("mine", "a"), edits.comment("loose", "b")],
            tags=[edits.tag("new")],
        )

        refused = await self.attempt(writes, writes.upsert(orm, payload))

        assert refused is not None and "at most 3 items" in refused[1], refused
        assert await self.state(writes, blog) == before
        orm = writes.new_orm(max_write_items=4)
        assert await self.attempt(writes, writes.upsert(orm, payload)) is None

    async def test_max_write_items_takes_a_positive_count(self, writes):
        for wrong in (0, -1, True, 2.5):
            with pytest.raises(ValueError, match="max_write_items"):
                writes.new_orm(max_write_items=wrong)


class AbstractTestBatchHooksCalledDirectly(Blog):
    """``find_many_for_upsert``, ``_get_many`` and ``scoped``, as an override calls them.

    Each backend's test class supplies ``fetch(db, query)``: the rows a
    query of its own reads.
    """

    @staticmethod
    def repo(writes: Any, base: type, **members: Any) -> Any:
        cls = type("Direct", (base,), members)
        repo = cls(writes.new_orm()._backend)
        repo.model = writes.m.Tag
        return repo

    @staticmethod
    async def both(writes: Any, repo: Any, name: str, *args: Any) -> Any:
        """*name* awaited through its async variant, and where the mode allows, sync.

        The two must agree; what they read is given as labels.
        """

        def labels(found: list[Any]) -> list[Any]:
            return [
                [label(row) for row in rows] if isinstance(rows, list) else _label(rows)
                for rows in found
            ]

        found = labels(await getattr(repo, f"{name}_async")(*args))
        if not writes.async_hooks and getattr(writes, "sync", True):
            assert (
                labels(await writes.write(lambda: getattr(repo, name)(*args))) == found
            )
        return found

    async def test_find_many_for_upsert_reads_each_lookups_rows(self, writes, blog):
        from tests.abstract.write_path_authorization import scoped_repo

        repo = self.repo(writes, scoped_repo(writes, [1, 2]))
        lookups = [{"name": "python"}, {"name": "go"}, {"name": "nope"}]

        found = await self.both(
            writes, repo, "find_many_for_upsert", writes.m.Tag, lookups, writes.info
        )

        assert found == [["python"], [], []]

    async def test_by_default_a_find_for_upsert_override_is_asked_each(
        self, writes, blog
    ):
        asked: list[str] = []

        def find_for_upsert(self, model, query, info):
            asked.append(query["name"])
            return {"python": blog_tag(writes, 1), "go": None}[query["name"]]

        repo = self.repo(writes, AbstractRepo, find_for_upsert=find_for_upsert)
        lookups = [{"name": "python"}, {"name": "go"}]
        found = await self.both(
            writes, repo, "find_many_for_upsert", writes.m.Tag, lookups, writes.info
        )

        assert found == [["python"], []]
        assert asked[:2] == ["python", "go"]

    async def test_get_many_reads_each_key(self, writes, blog):
        from tests.abstract.write_path_authorization import scoped_repo

        repo = self.repo(writes, scoped_repo(writes, [1, 2]))

        found = await self.both(
            writes, repo, "_get_many", writes.m.Tag, [2, 3, 1, 9], writes.info
        )

        assert found == ["rust", None, "python", None]

    async def test_keys_the_batch_cannot_tell_are_read_one_by_one(self, writes, blog):
        """Text keys the database reads as numbers come back keyed by numbers."""
        repo = self.repo(writes, AbstractRepo)

        found = await self.both(
            writes, repo, "_get_many", writes.m.Tag, ["3", "1"], writes.info
        )

        assert found == ["go", "python"]

    async def test_by_default_a_get_override_is_asked_each(self, writes, blog):
        tags = {row.id: row for row in await writes.rows(writes.m.Tag)}

        def _get(self, model, pk, info):
            return tags.get(pk)

        repo = self.repo(writes, AbstractRepo, _get=_get)

        found = await self.both(
            writes, repo, "_get_many", writes.m.Tag, [3, 9], writes.info
        )

        assert found == ["go", None]

    async def test_a_get_many_override_is_used_for_the_async_variant(
        self, writes, blog
    ):
        tags = {row.id: row for row in await writes.rows(writes.m.Tag)}

        def _get_many(self, model, pks, info):
            return [tags.get(pk) for pk in pks]

        repo = self.repo(writes, AbstractRepo, _get_many=_get_many)

        found = await repo._get_many_async(writes.m.Tag, [1, 9], writes.info)

        assert [_label(row) for row in found] == ["python", None]

    async def test_scoped_is_the_scope_query_of_every_row(self, writes, blog):
        from tests.abstract.write_path_authorization import scoped_repo

        repo = self.repo(writes, scoped_repo(writes, [1, 2]))

        rows = await self.fetch(writes, repo.scoped(writes.m.Tag, writes.info))

        assert sorted(label(row) for row in rows) == ["python", "rust"]


def _label(row: Any) -> Any:
    return None if row is None else label(row)


def blog_tag(writes: Any, pk: int) -> Any:
    """A stand-in for the tag *pk* the blog seeded, as an override's lookup gives it."""
    return writes.m.Tag(id=pk, name={1: "python", 2: "rust", 3: "go"}[pk])
