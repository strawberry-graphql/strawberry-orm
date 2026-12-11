"""``batch_writes=True`` writes a write's rows together, as each would be written.

With batching on, the updates, links and (where the database hands back
the keys of a bulk insert) inserts a write makes are put off, and written
together, one statement for each table and set of columns, before the next
statement runs, before a row not inserted yet is handed to code of yours,
and as the write ends. Each case here expects the same outcome with
batching off and on, or counts the statements that write.

Each backend supplies a ``writes`` fixture
(:class:`~tests.abstract.write_path_authorization.WriteDb`) and, on the test
class:

* ``statements(writes)``: an async context manager collecting the SQL the
  database runs in it, as ``counted["sql"]``;
* ``inserts_together``: whether new rows go in one statement (Tortoise
  inserts each as it is created, and SQLAlchemy each on SQLite, which
  cannot hand back the keys of many in the order they were sent);
* ``delete_behind(info, model, pk)``: delete a row without the ORM knowing,
  as a hook would, awaitable where the hooks are;
* ``saving_its_own_way(model)`` and ``listening_to_saves(model)``: context
  managers giving *model* a save of its own, and a listener to each save,
  each yielding the keys of the rows saved through it.
"""

from contextlib import suppress
from typing import Any

import pytest

from strawberry_orm import AbstractRepo
from tests.abstract.batched_writes import BATCH, AbstractTestBatchedWrites, Edits
from tests.abstract.write_path_authorization import Blog, item, member

WRITES = ("INSERT", "UPDATE", "DELETE")

#: A user's posts, created with their tags.
USERS = {
    "_meta": {"update": ["name"], "upsert": {"where": ["name"], "onMatch": "UPDATE"}},
    "posts": {
        "_meta": {"create": ["title", "body"]},
        "tags": {"_meta": {"create": ["name"]}},
    },
}

#: Comments whose author a write can create.
AUTHORED = {
    "_meta": {"update": ["title"], "upsert": {"where": ["title"], "onMatch": "UPDATE"}},
    "comments": {
        "_meta": {
            "create": ["body"],
            "update": ["body"],
            "upsert": {"where": ["body"], "onMatch": "UPDATE"},
        },
        "author": {"_meta": {"create": ["name", "email"]}},
    },
    "tags": {"_meta": {"create": ["name"]}},
}


def written(counted: dict[str, Any]) -> list[str]:
    """The statements in *counted* that write."""
    return [
        sql
        for sql in counted["sql"]
        if sql.lstrip().split(None, 1)[0].upper() in WRITES
    ]


class AbstractTestBulkWrites(Blog):
    inserts_together = True
    state = staticmethod(AbstractTestBatchedWrites.state)
    attempt = staticmethod(AbstractTestBatchedWrites.attempt)

    async def comments_on(
        self, writes: Any, post: Any, author: Any, count: int
    ) -> list[int]:
        """Add *count* comments to *post*, keyed from 10 on; their keys."""
        rows = await writes.rows(writes.m.Comment)
        start = max(10, *(row.id + 1 for row in rows))
        for pk in range(start, start + count):
            await writes.create(
                writes.m.Comment, id=pk, body=f"c{pk}", post=post, author=author
            )
        return list(range(start, start + count))

    async def counted_write(self, writes: Any, call: Any) -> list[str]:
        async with self.statements(writes) as counted:
            refused = await self.attempt(writes, call)
            assert refused is None, refused
        return written(counted)

    # -- Fewer statements ---------------------------------------------------------

    async def test_a_lists_updates_are_one_statement(self, writes, blog):
        m = writes.m
        pks = await self.comments_on(writes, blog.hello, blog.alice, 9)
        orm = writes.new_orm(batch_writes=True)
        edits = Edits(orm, m)
        statements = []
        for updated in (pks[:3], pks[3:]):
            payload = edits.post(
                comments=[edits.comment(f"c{pk}", f"u{pk}") for pk in updated]
            )
            statements.append(
                await self.counted_write(writes, writes.upsert(orm, payload))
            )

        assert len(statements[0]) == len(statements[1]) == 1, statements
        assert [row.body for row in await writes.rows(m.Comment)][5:] == [
            f"u{pk}" for pk in pks
        ]

    async def test_new_rows_and_their_links_are_written_together(self, writes, blog):
        m = writes.m
        orm = writes.new_orm(batch_writes=True)
        edits = Edits(orm, m)
        statements = []
        for names in (["a", "b", "c"], ["d", "e", "f", "g", "h", "i"]):
            payload = edits.post(tags=[edits.new_tag(name) for name in names])
            statements.append(
                await self.counted_write(writes, writes.upsert(orm, payload))
            )

        if self.inserts_together:
            assert len(statements[0]) == len(statements[1]) == 2, statements
        else:
            # One insert for each tag; their links together.
            assert [len(each) for each in statements] == [4, 7], statements
        state = await self.state(writes, blog)
        assert state["hello"] == sorted(["go", "python", *"abcdefghi"])

    async def test_rows_a_ref_list_links_are_linked_together(self, writes, blog):
        from tests.abstract.write_path_authorization import TagUpdate

        m = writes.m
        tags = [
            await writes.create(m.Tag, id=pk, name=f"t{pk}") for pk in range(10, 20)
        ]
        orm = writes.new_orm(batch_writes=True)
        ref = orm.ref(m.Tag, update=TagUpdate)
        statements = []
        # The first write may read the post's tags, which writes what it put off.
        for linked in (tags[:1], tags[1:4], tags[4:]):
            refs = [item(ref, "update", id=str(tag.id)) for tag in linked]
            statements.append(
                await self.counted_write(
                    writes, writes.refs(orm, blog.hello, "tags", refs)
                )
            )

        assert len(statements[1]) == len(statements[2]) == 1, statements
        assert (await self.state(writes, blog))["hello"] == sorted(
            ["go", "python", *(tag.name for tag in tags)]
        )

    @pytest.mark.parametrize("batch", BATCH)
    async def test_a_value_an_earlier_update_freed_can_be_taken(
        self, writes, blog, batch
    ):
        """A unique column's update is written in turn, not put off."""
        from tests.abstract.write_path_authorization import TagCreate, TagUpdate

        m = writes.m
        orm = writes.new_orm(batch_writes=batch)
        ref = orm.ref(m.Tag, update=TagUpdate, create=TagCreate)

        await writes.refs(
            orm,
            blog.hello,
            "tags",
            [
                item(ref, "update", id="1", name="py"),
                item(ref, "update", id="3", name="python"),
                item(ref, "create", name="go"),
            ],
        )

        assert (await self.state(writes, blog))["hello"] == ["go", "py", "python"]

    async def test_links_across_new_parents_are_written_together(self, writes, blog):
        m = writes.m
        orm = writes.new_orm(batch_writes=True)
        upsert = orm.mutations.upsert_node_input(
            model=m.User, project=USERS, name="BulkUser"
        )
        post_item = member(upsert, "update", "posts")
        post = member(post_item, "create")
        tag_item = member(post, "tags")

        def posts(titles: list[str]) -> Any:
            return upsert(
                where=member(upsert, "where")(name="Carol"),
                update=member(upsert, "update")(
                    posts=[
                        post_item(
                            create=post(
                                title=title,
                                body="B",
                                tags=[
                                    tag_item(
                                        create=member(tag_item, "create")(
                                            name=f"{title}{n}"
                                        )
                                    )
                                    for n in range(2)
                                ],
                            )
                        )
                        for title in titles
                    ]
                ),
            )

        statements = [
            await self.counted_write(writes, writes.upsert(orm, posts(titles)))
            for titles in (["p", "q"], ["r", "s", "t", "u"])
        ]

        if self.inserts_together:
            # The posts, the tags and the links.
            assert len(statements[0]) == len(statements[1]) == 3, statements
        else:
            assert [len(each) for each in statements] == [7, 13], statements
        posts_of_carol = {
            row.title: row.id
            for row in await writes.rows(m.Post)
            if row.author_id == blog.carol.id
        }
        assert sorted(posts_of_carol) == ["p", "q", "r", "s", "t", "u"]
        for title in posts_of_carol:
            post_row = next(
                row for row in await writes.rows(m.Post) if row.title == title
            )
            assert sorted(
                row.name for row in await writes.related(post_row, "tags")
            ) == [f"{title}0", f"{title}1"]

    # -- As each row would be written -----------------------------------------------

    @pytest.mark.parametrize("batch", BATCH)
    async def test_a_link_to_a_new_row_takes_its_key(self, writes, blog, batch):
        m = writes.m
        orm = writes.new_orm(batch_writes=batch)
        edits = Edits(orm, m, project=AUTHORED, name="BulkAuthored")
        upsert = member(edits.comment_item, "upsert")
        link = member(upsert, "update", "author")
        made = member(upsert, "create", "author")

        def author(link: Any, body: str) -> Any:
            return link(
                create=member(link, "create")(
                    name=f"by {body}", email=f"{body}@example.com"
                )
            )

        # Matched rows linked to new rows, and new rows holding new rows.
        payload = edits.post(
            comments=[
                edits.comment_item(
                    upsert=upsert(
                        where=member(upsert, "where")(body=body),
                        update=member(upsert, "update")(
                            body=f"{body}!", author=author(link, body)
                        ),
                        create=member(upsert, "create")(
                            body=body, author=author(made, body)
                        ),
                    )
                )
                for body in ("mine", "new", "loose", "newer")
            ]
        )

        refused = await self.attempt(writes, writes.upsert(orm, payload))
        assert refused is None, refused
        users = {row.id: row.name for row in await writes.rows(m.User)}
        authors = {
            row.body: users[row.author_id] for row in await writes.rows(m.Comment)
        }
        assert authors == {
            "mine!": "by mine",
            "theirs": "Alice",
            "reply": "Alice",
            "their reply": "Alice",
            "loose!": "by loose",
            "new": "by new",
            "newer": "by newer",
        }

    @pytest.mark.parametrize("batch", BATCH)
    async def test_a_hook_reads_what_the_write_wrote_before_it(
        self, writes, blog, batch
    ):
        m = writes.m
        seen: list[str] = []

        if writes.async_hooks:

            class Reading(AbstractRepo):
                async def can_update(self, instance, data, info):
                    if instance.body == "loose":
                        seen.append((await self._get_async(m.Comment, 1, info)).body)
                    return True

        else:

            class Reading(AbstractRepo):
                def can_update(self, instance, data, info):
                    if instance.body == "loose":
                        seen.append(self._get(m.Comment, 1, info).body)
                    return True

        orm = writes.new_orm(batch_writes=batch, repos={m.Comment: Reading})
        edits = Edits(orm, m)
        payload = edits.post(
            comments=[edits.comment("mine", "mine!"), edits.comment("loose", "loose!")]
        )

        assert await self.attempt(writes, writes.upsert(orm, payload)) is None
        assert seen == ["mine!"]

    @pytest.mark.parametrize("batch", BATCH)
    async def test_a_refused_insert_stays_refused_when_a_hook_caught_it(
        self, writes, blog, batch
    ):
        m = writes.m

        if writes.async_hooks:

            class Catching(AbstractRepo):
                async def can_create(self, data, info):
                    if data["name"] == "after":
                        with suppress(Exception):
                            await self._get_async(m.Tag, 1, info)
                    return True

        else:

            class Catching(AbstractRepo):
                def can_create(self, data, info):
                    if data["name"] == "after":
                        with suppress(Exception):
                            self._get(m.Tag, 1, info)
                    return True

        orm = writes.new_orm(batch_writes=batch, repos={m.Tag: Catching})
        edits = Edits(orm, m)
        before = await self.state(writes, blog)
        payload = edits.post(tags=[edits.new_tag("python"), edits.new_tag("after")])

        refused = await self.attempt(writes, writes.upsert(orm, payload))

        assert refused == ("ValueError", "The database refused the write"), refused
        assert await self.state(writes, blog) == before

    @pytest.mark.parametrize("batch", BATCH)
    async def test_a_row_gone_since_it_was_read_is_refused_alike(
        self, writes, blog, batch
    ):
        m = writes.m
        delete_behind = self.delete_behind

        if writes.async_hooks:

            class Deleting(AbstractRepo):
                async def can_update(self, instance, data, info):
                    if instance.body == "loose":
                        await delete_behind(info, m.Comment, 5)
                    return True

        else:

            class Deleting(AbstractRepo):
                def can_update(self, instance, data, info):
                    if instance.body == "loose":
                        delete_behind(info, m.Comment, 5)
                    return True

        orm = writes.new_orm(batch_writes=batch, repos={m.Comment: Deleting})
        edits = Edits(orm, m)
        before = await self.state(writes, blog)
        # The row goes after it was read, so it is saved, and not inserted again.
        payload = edits.post(
            comments=[
                edits.comment("mine", "mine!"),
                edits.comment("loose", "loose!"),
                edits.comment("reply", "reply!"),
            ]
        )

        refused = await self.attempt(writes, writes.upsert(orm, payload))

        assert refused == ("ValueError", "The database refused the write"), refused
        assert await self.state(writes, blog) == before

    @pytest.mark.parametrize("batch", BATCH)
    async def test_a_refused_save_stays_refused_when_a_hook_caught_it(
        self, writes, blog, batch
    ):
        m = writes.m
        delete_behind = self.delete_behind

        if writes.async_hooks:

            class Catching(AbstractRepo):
                async def can_update(self, instance, data, info):
                    if instance.body == "loose":
                        await delete_behind(info, m.Comment, 5)
                    if instance.body == "reply":
                        with suppress(Exception):
                            await self._get_async(m.Comment, 1, info)
                    return True

        else:

            class Catching(AbstractRepo):
                def can_update(self, instance, data, info):
                    if instance.body == "loose":
                        delete_behind(info, m.Comment, 5)
                    if instance.body == "reply":
                        with suppress(Exception):
                            self._get(m.Comment, 1, info)
                    return True

        orm = writes.new_orm(batch_writes=batch, repos={m.Comment: Catching})
        edits = Edits(orm, m)
        before = await self.state(writes, blog)
        payload = edits.post(
            comments=[
                edits.comment("mine", "mine!"),
                edits.comment("loose", "loose!"),
                edits.comment("reply", "reply!"),
            ]
        )

        refused = await self.attempt(writes, writes.upsert(orm, payload))

        assert refused == ("ValueError", "The database refused the write"), refused
        assert await self.state(writes, blog) == before

    @pytest.mark.parametrize("batch", BATCH)
    async def test_one_row_read_twice_is_saved_in_turn(self, writes, blog, batch):
        from tests.abstract.write_path_authorization import CommentUpdate

        m = writes.m
        orm = writes.new_orm(batch_writes=batch)
        ref = orm.ref(m.Comment, update=CommentUpdate)

        await writes.refs(
            orm,
            blog.hello,
            "comments",
            [
                item(ref, "update", id="1", body="first"),
                item(ref, "update", id="5", body="loose!"),
                item(ref, "update", id="1", body="second"),
            ],
        )

        bodies = {row.id: row.body for row in await writes.rows(m.Comment)}
        assert (bodies[1], bodies[5]) == ("second", "loose!")

    # -- Saved one at a time ------------------------------------------------------

    @pytest.mark.parametrize("own", ["save", "listener"])
    async def test_rows_saved_their_own_way_are_saved_each(self, writes, blog, own):
        m = writes.m
        pks = await self.comments_on(writes, blog.hello, blog.alice, 3)
        orm = writes.new_orm(batch_writes=True)
        edits = Edits(orm, m)
        payload = edits.post(
            comments=[edits.comment(f"c{pk}", f"c{pk}!") for pk in pks]
        )
        observing = (
            self.saving_its_own_way if own == "save" else self.listening_to_saves
        )

        with observing(m.Comment) as saved:
            assert await self.attempt(writes, writes.upsert(orm, payload)) is None

        assert sorted(saved) == pks
        assert [row.body for row in await writes.rows(m.Comment)][5:] == [
            f"c{pk}!" for pk in pks
        ]

    async def test_a_repo_writing_rows_its_own_way_writes_each(self, writes, blog):
        m = writes.m
        pks = await self.comments_on(writes, blog.hello, blog.alice, 3)
        saved: list[int] = []
        created: list[str] = []

        if writes.async_hooks:

            class Own(AbstractRepo):
                async def _save_async(self, instance, info):
                    saved.append(instance.id)
                    await AbstractRepo._save_async(self, instance, info)

                async def _create_async(self, model, data, info):
                    created.append(data["name"])
                    return await AbstractRepo._create_async(self, model, data, info)

        else:

            class Own(AbstractRepo):
                def _save(self, instance, info):
                    saved.append(instance.id)
                    AbstractRepo._save(self, instance, info)

                def _create(self, model, data, info):
                    created.append(data["name"])
                    return AbstractRepo._create(self, model, data, info)

        orm = writes.new_orm(batch_writes=True, repos={m.Comment: Own, m.Tag: Own})
        edits = Edits(orm, m)
        payload = edits.post(
            comments=[edits.comment(f"c{pk}", f"c{pk}!") for pk in pks],
            tags=[edits.new_tag("x"), edits.new_tag("y")],
        )

        assert await self.attempt(writes, writes.upsert(orm, payload)) is None
        assert (sorted(saved), created) == (pks, ["x", "y"])
        assert (await self.state(writes, blog))["hello"] == ["go", "python", "x", "y"]

    async def test_authorize_is_told_a_new_rows_key(self, writes, blog):
        m = writes.m
        told: list[tuple[str, Any]] = []

        def authorize(action, model, pk, info):
            if model is m.Tag:
                told.append((action, pk))
            return True

        orm = writes.new_orm(batch_writes=True)
        edits = Edits(orm, m)
        payload = edits.post(tags=[edits.new_tag("x")])

        assert (
            await self.attempt(writes, writes.upsert(orm, payload, authorize=authorize))
            is None
        )
        tags = {row.name: row.id for row in await writes.rows(m.Tag)}
        assert ("create", None) in told
        assert all(pk in {None, tags["x"]} for _action, pk in told), told
