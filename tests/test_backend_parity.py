"""Meta-reflection test ensuring all backends have matching test coverage.

Uses ast introspection to collect test file names, class names, and method names
from all backends, then asserts they are identical sets. This catches parity
drift automatically when a developer adds a test to one backend but not the other.
"""

import ast
from pathlib import Path

SA_DIR = Path(__file__).parent / "backends" / "sqlalchemy"
DJ_DIR = Path(__file__).parent / "backends" / "django"
TORT_DIR = Path(__file__).parent / "backends" / "tortoise"

EXCLUDED_FILES = {
    "test_query_session_resolution.py",
    "test_query_queryset_detection.py",
    "test_queryset_detection.py",
    "test_query_async_session.py",
    "test_internal_sqlalchemy_extra_coverage.py",
    "test_internal_backend_coverage.py",
    # Backend-specific query reflection; the shared behaviour is asserted by
    # test_batching_differential.py and test_batching_security.py.
    "test_batching_internals.py",
    "test_grouping.py",
    # Only Django has a current time zone to cut a date period in.
    "test_grouping_in_a_time_zone.py",
    "test_lazy_resolution.py",
    "test_lazy_query_logging.py",
    "test_mutation_meta_ops.py",
    # Column-only relationships, which only SQLAlchemy has.
    "test_insert_only_upserts_sqlalchemy.py",
    # Sessions, column types and statements only SQLAlchemy has.
    "test_sqlalchemy_specifics.py",
    # A one-to-one written from the row without the foreign key, and a
    # primaryjoin narrower than its keys: only SQLAlchemy's mapper declares them.
    "test_relationship_shapes.py",
    # Composite keys through a secondary, and scopes kept as a subquery or as
    # loader criteria, which only SQLAlchemy has.
    "test_relation_count_sqlalchemy.py",
    "test_filter_columns_sqlalchemy.py",
    # Such a one-to-one holding a row by its key or its discriminator, and a
    # subclass typing its rows again: only SQLAlchemy's mapper declares them.
    "test_identity_columns_sqlalchemy.py",
    # Rows read through aliased(), a subquery or an aliased with_polymorphic():
    # only SQLAlchemy reads a model under another name.
    "test_aliased_roots.py",
    # Only Django runs sync ORM reads from async resolvers, so only it has a
    # worker thread to keep loaded reads out of.
    "test_async_inline_reads.py",
    # Only Django skips a prefetch whose relation a select_related in the
    # query one level up has already cached.
    "test_scoped_prefetch_trust.py",
    # Django and Tortoise load onto rows the app keeps between requests in
    # place; a SQLAlchemy row belongs to a session, whose turn window covers it.
    "test_shared_rows.py",
    # Subclasses of Django's relation fields, as django-mptt and modelcluster
    # declare, and contenttypes' GenericRelation.
    "test_relation_field_subclasses.py",
    # Subclasses a discriminator reads back as themselves, which only
    # SQLAlchemy maps.
    "test_write_lookup_scopes_polymorphic.py",
    # Only SQLAlchemy reads a subclass row through its base as the subclass,
    # and Django refuses a multi-table parent link to a composite key.
    "test_whole_row_keys_subclasses.py",
    # How each backend tells which rows batch_writes may write together; the
    # shared behaviour is asserted by test_bulk_writes.py.
    "test_bulk_write_internals.py",
}

EXCLUDED_METHODS = {
    # Django prefetches a many-to-many view with to_attr like any other, so
    # there is nothing for it to refuse.
    (
        "test_on.py",
        "TestVia",
        "test_on_through_an_association_table_is_refused",
    ),
    # Django is the only backend with a usable no-optimizer path: SQLAlchemy
    # leaves even a root field unmaterialized without it.
    (
        "test_on.py",
        "TestVia",
        "test_the_scope_holds_without_the_optimizer",
    ),
    # Django prefetches a second view with to_attr, so batching is irrelevant
    # there and there is nothing to refuse.
    (
        "test_on.py",
        "TestVia",
        "test_on_with_batching_off_is_refused",
    ),
    (
        "test_query_error_handling.py",
        "TestQueryErrorHandling",
        "test_missing_session_raises_runtime_error",
    ),
    (
        "test_query_async_execution.py",
        "TestAsyncExecution",
        "test_async_nested_fk_without_custom_resolver",
    ),
    (
        "test_query_async_execution.py",
        "TestAsyncExecution",
        "test_async_custom_orm_field_resolver",
    ),
    (
        "test_query_async_execution.py",
        "TestAsyncExecution",
        "test_async_relay_connection_filter_and_order",
    ),
    (
        "test_query_async_execution.py",
        "TestAsyncExecution",
        "test_async_nested_orm_connection_on_orm_type",
    ),
    (
        "test_query_relay_connection.py",
        "TestRelayConnectionFilteringAndOrdering",
        "test_async_filter_and_order_are_applied_before_pagination",
    ),
    (
        "test_query_filter_reference_lookup.py",
        "TestQueryFilterReferenceLookup",
        "test_object_author_id_filter_avoids_join",
    ),
    (
        "test_query_filter_reference_lookup.py",
        "TestQueryFilterReferenceLookup",
        "test_object_author_name_filter_may_join",
    ),
}


TORT_EXCLUDED_FILES = {
    # A connection over a relation is refused on Tortoise, so its file asserts
    # that rather than the behaviour the other two share.
    "test_relation_connection.py",
    # The prefetch cache checks of Tortoise's filterable relation resolver,
    # which the other two backends do not share.
    "test_prefetched_relations.py",
    # Tortoise only executes asynchronously, so it has no second variant to
    # pair with the sync and async classes the other two run.
    "test_relay_connection_pagination.py",
    "test_relay_connection_ties.py",
    # on= is refused on Tortoise, so its test_on.py asserts that rather than
    # the behaviour the other two share, and the duplicate-lookup case it
    # brings cannot arise there at all.
    "test_on.py",
    "test_on_duplicate_lookups.py",
    "test_query_session_resolution.py",
    "test_query_queryset_detection.py",
    "test_query_async_session.py",
    "test_query_async_optimizer_path.py",
    "test_query_one_to_one_runtime.py",
    "test_mutation_node_graph.py",
    "test_query_e2e_extra.py",
    "test_query_basic.py",
    "test_query_filter_field_lookups.py",
    "test_query_filter_boolean_operators.py",
    "test_query_filter_nested_conditions.py",
    "test_query_filter_relationships.py",
    "test_query_filter_object_traversal.py",
    "test_query_filter_object_project.py",
    "test_query_order_direction_and_nulls.py",
    "test_query_order_object_traversal.py",
    "test_query_auto_resolution.py",
    "test_query_type_generation.py",
    "test_query_nested_resolution.py",
    "test_query_self_is_model.py",
    "test_query_multiple_types.py",
    "test_query_scope_rows.py",
    "test_query_error_handling.py",
    "test_mutation_crud.py",
    "test_query_field_hints.py",
    "test_mutation_ref_list.py",
    "test_query_optimizer.py",
    "test_backend.py",
    "test_ref_type.py",
    "test_internal_tortoise_extra_coverage.py",
    "test_query_filter_relation_presence.py",
    "test_query_filter_reference_lookup.py",
    "test_query_filter_reference_lookup_custom_pk.py",
    "test_lazy_query_logging.py",
    "test_mutation_meta_ops.py",
    # Tortoise copies a base's fields into its subclass's table, so no row is
    # a row of another model whose repo a write's lookup must answer to.
    "test_write_lookup_scopes.py",
}


def _collect_test_structure(directory: Path) -> dict[str, dict[str, list[str]]]:
    """Parse all test_*.py files in *directory* and build a structure of
    {filename: {ClassName: [method_names]}} using the ast module."""
    result: dict[str, dict[str, list[str]]] = {}

    for filepath in sorted(directory.glob("test_*.py")):
        tree = ast.parse(filepath.read_text(), filename=str(filepath))
        classes: dict[str, list[str]] = {}

        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                methods = [
                    n.name
                    for n in node.body
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and n.name.startswith("test_")
                ]
                if methods:
                    classes[node.name] = sorted(methods)

        if classes:
            result[filepath.name] = classes

    return result


def _filter_structure(
    struct: dict[str, dict[str, list[str]]],
    excluded_files: set[str],
    excluded_methods: set[tuple[str, str, str]] | None = None,
) -> dict[str, dict[str, list[str]]]:
    """Remove excluded files and methods from a test structure."""
    result: dict[str, dict[str, list[str]]] = {}
    for fname, classes in struct.items():
        if fname in excluded_files:
            continue
        filtered_classes: dict[str, list[str]] = {}
        for cls_name, methods in classes.items():
            filtered = [
                m
                for m in methods
                if not excluded_methods or (fname, cls_name, m) not in excluded_methods
            ]
            if filtered:
                filtered_classes[cls_name] = filtered
        if filtered_classes:
            result[fname] = filtered_classes
    return result


class TestBackendParity:
    def test_sa_django_same_test_files(self):
        sa_struct = _filter_structure(_collect_test_structure(SA_DIR), EXCLUDED_FILES)
        dj_struct = _filter_structure(_collect_test_structure(DJ_DIR), EXCLUDED_FILES)

        sa_files = set(sa_struct.keys())
        dj_files = set(dj_struct.keys())

        sa_only = sa_files - dj_files
        dj_only = dj_files - sa_files

        assert not sa_only and not dj_only, (
            f"Test file mismatch!\n"
            f"  SA only: {sorted(sa_only) or 'none'}\n"
            f"  Django only: {sorted(dj_only) or 'none'}"
        )

    def test_sa_django_same_test_classes(self):
        sa_struct = _filter_structure(_collect_test_structure(SA_DIR), EXCLUDED_FILES)
        dj_struct = _filter_structure(_collect_test_structure(DJ_DIR), EXCLUDED_FILES)

        common_files = set(sa_struct.keys()) & set(dj_struct.keys())
        mismatches = []

        for fname in sorted(common_files):
            sa_classes = set(sa_struct[fname].keys())
            dj_classes = set(dj_struct[fname].keys())
            sa_only = sa_classes - dj_classes
            dj_only = dj_classes - sa_classes
            if sa_only or dj_only:
                mismatches.append(
                    f"  {fname}:\n"
                    f"    SA only classes: {sorted(sa_only) or 'none'}\n"
                    f"    Django only classes: {sorted(dj_only) or 'none'}"
                )

        assert not mismatches, "Test class mismatch between backends!\n" + "\n".join(
            mismatches
        )

    def test_sa_django_same_test_methods(self):
        sa_struct = _filter_structure(
            _collect_test_structure(SA_DIR), EXCLUDED_FILES, EXCLUDED_METHODS
        )
        dj_struct = _filter_structure(
            _collect_test_structure(DJ_DIR), EXCLUDED_FILES, EXCLUDED_METHODS
        )

        common_files = set(sa_struct.keys()) & set(dj_struct.keys())
        mismatches = []

        for fname in sorted(common_files):
            sa_classes = sa_struct[fname]
            dj_classes = dj_struct[fname]
            common_classes = set(sa_classes.keys()) & set(dj_classes.keys())

            for cls_name in sorted(common_classes):
                sa_methods = set(sa_classes[cls_name])
                dj_methods = set(dj_classes[cls_name])
                sa_only = sa_methods - dj_methods
                dj_only = dj_methods - sa_methods
                if sa_only or dj_only:
                    mismatches.append(
                        f"  {fname}::{cls_name}:\n"
                        f"    SA only: {sorted(sa_only) or 'none'}\n"
                        f"    Django only: {sorted(dj_only) or 'none'}"
                    )

        assert not mismatches, "Test method mismatch between backends!\n" + "\n".join(
            mismatches
        )

    def test_tortoise_has_common_tests(self):
        """Verify Tortoise has parity with SA/Django for non-excluded tests."""
        sa_struct = _filter_structure(
            _collect_test_structure(SA_DIR),
            EXCLUDED_FILES | TORT_EXCLUDED_FILES,
        )
        tort_struct = _filter_structure(
            _collect_test_structure(TORT_DIR),
            EXCLUDED_FILES | TORT_EXCLUDED_FILES,
        )

        sa_files = set(sa_struct.keys())
        tort_files = set(tort_struct.keys())
        sa_only = sa_files - tort_files
        tort_only = tort_files - sa_files

        assert not sa_only and not tort_only, (
            f"Test file mismatch (SA vs Tortoise, excluding known gaps)!\n"
            f"  SA only: {sorted(sa_only) or 'none'}\n"
            f"  Tortoise only: {sorted(tort_only) or 'none'}"
        )

        common_files = sa_files & tort_files
        mismatches = []
        for fname in sorted(common_files):
            sa_classes = set(sa_struct[fname].keys())
            tort_classes = set(tort_struct[fname].keys())
            sa_only_cls = sa_classes - tort_classes
            tort_only_cls = tort_classes - sa_classes
            if sa_only_cls or tort_only_cls:
                mismatches.append(
                    f"  {fname}:\n"
                    f"    SA only classes: {sorted(sa_only_cls) or 'none'}\n"
                    f"    Tortoise only classes: {sorted(tort_only_cls) or 'none'}"
                )

        assert not mismatches, "Test class mismatch (SA vs Tortoise)!\n" + "\n".join(
            mismatches
        )
