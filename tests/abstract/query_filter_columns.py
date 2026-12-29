"""``aggregate`` and ``compare`` in a filter: bounds on totals, and columns
tested against columns.

Backends supply:

``make_orm(**options)``   a fresh ORM with *options*
``models``                ``Customer``, ``Loan``, ``Payment`` and ``Badge``,
                          over a database holding the seed
``run(schema, query)``    awaitable result of running *query*
``narrow``                ``exclude``, ``(query, model, field, value)``
                          returning *query* without the rows where *field* is
                          *value*

The seed is in ``CUSTOMERS``, ``LOANS``, ``PAYMENTS``, ``BADGES`` and
``AWARDS``: loan C has no payment and next to no columns, a payment of A's has
neither amount nor date, and A is linked to badge X twice.
"""

import datetime
from decimal import Decimal

import pytest
import strawberry
from strawberry.schema.config import StrawberryConfig

from strawberry_orm import filter_field
from strawberry_orm.types import auto

D, DT = datetime.date, datetime.datetime

CUSTOMERS = [{"id": 1, "name": "Ann"}, {"id": 2, "name": "Ben"}]
LOANS = [
    {
        "id": 1,
        "name": "A",
        "customer_id": 1,
        "previous_id": None,
        "applied_on": D(2026, 1, 1),
        "signed_on": D(2026, 1, 1),
        "opened_at": DT(2026, 1, 31),
        "amount": Decimal("100.50"),
        "expected": 100,
        "ratio": 1.5,
        "status": "open",
    },
    {
        "id": 2,
        "name": "B",
        "customer_id": 1,
        "previous_id": 1,
        "applied_on": D(2026, 1, 1),
        "signed_on": D(2026, 2, 1),
        "opened_at": DT(2026, 1, 31, 12, 30, 0, 250_000),
        "amount": Decimal("100.00"),
        "expected": 100,
        "ratio": 0.5,
        "status": "late",
    },
    {
        "id": 3,
        "name": "C",
        "customer_id": 2,
        "previous_id": 2,
        "applied_on": None,
        "signed_on": None,
        "opened_at": None,
        "amount": None,
        "expected": 10,
        "ratio": None,
        "status": "open",
    },
    {
        "id": 4,
        "name": "D",
        "customer_id": 2,
        "previous_id": None,
        "applied_on": D(2026, 1, 15),
        "signed_on": D(2026, 3, 1),
        "opened_at": DT(2026, 3, 1, 8),
        "amount": Decimal("250.25"),
        "expected": 100,
        "ratio": 2.5,
        "status": None,
    },
]
PAYMENTS = [
    {
        "id": number,
        "name": f"P{number}",
        "loan_id": loan,
        "amount": None if amount is None else Decimal(amount),
        "points": points,
        "paid_on": None if received is None else received.date(),
        "received_at": received,
        "status": status,
    }
    for number, loan, amount, points, received, status in [
        (1, 1, "10.00", 1, DT(2026, 1, 30, 10), "open"),
        (2, 1, "20.50", 5, DT(2026, 2, 10), "late"),
        (3, 1, None, None, None, "open"),
        (4, 2, "100.00", 3, DT(2026, 1, 31, 12, 30, 0, 250_000), "late"),
        (5, 4, "300.25", 9, DT(2026, 3, 2), "open"),
    ]
]
BADGES = [{"id": 1, "name": "X", "points": 4}, {"id": 2, "name": "Y", "points": 6}]
AWARDS = [
    {"id": number, "loan_id": loan, "badge_id": badge}
    for number, (loan, badge) in enumerate([(1, 1), (1, 1), (1, 2), (2, 2)], 1)
]


def make_schema(orm, models, narrow=None, hidden=None, *, show=(), config=None):
    """Customers, their loans, and the payments and badges of those.

    *hidden* names, by model, the ``(field, value)`` a type's scope hides.
    *show*, when given, is the only columns the loan type shows.
    """
    hidden = hidden or {}

    def scoped(cls, model):
        if model in hidden:
            field, value = hidden[model]
            cls.scope_rows = classmethod(
                lambda cls, query, info: narrow.exclude(query, model, field, value)
            )
        return cls

    def built(name, model, columns, **relations):
        cls = type(
            f"{name}Type",
            (),
            {"__annotations__": {**dict.fromkeys(columns, auto), **relations}},
        )
        if model is models.Loan:
            cls.__annotations__ |= {"previous": cls | None, "renewals": list[cls]}
        return orm.type(model, name=f"Fc{name}", filters=orm.filter(model))(
            scoped(cls, model)
        )

    badge = built("Badge", models.Badge, ("id", "name", "points"))
    # Registered ahead of the loans' own, whose types lead back to each other.
    orm.filter(models.Payment)
    loan_columns = show or (
        *("id", "name", "applied_on", "signed_on", "opened_at", "amount"),
        *("expected", "ratio", "status"),
    )
    payment_columns = (
        *("id", "name", "amount", "points", "paid_on", "received_at", "status"),
    )
    payment = built("Payment", models.Payment, payment_columns)
    loan = built(
        "Loan",
        models.Loan,
        loan_columns,
        badges=list[badge],
        payments=list[payment],
    )
    customer = built("Customer", models.Customer, ("id", "name"), loans=list[loan])
    query = strawberry.type(
        type(
            "Query",
            (),
            {
                "__annotations__": {
                    "customers": list[customer],
                    "loans": list[loan],
                    "payments": list[payment],
                },
                **{
                    name: orm.field.auto()
                    for name in ("customers", "loans", "payments")
                },
            },
        )
    )
    return orm.schema(query=query, **({"config": config} if config else {}))


@pytest.fixture
def orm(make_orm):
    return make_orm()


@pytest.fixture
def schema(orm, models):
    return make_schema(orm, models)


@pytest.fixture
def kept(run, schema):
    """``await kept(filter, root)``: the names of the rows *filter* keeps."""

    async def _kept(filter_, root="loans", schema=schema):
        result = await run(schema, f"{{ {root}(filter: {filter_}) {{ name }} }}")
        assert result.errors is None, result.errors
        return "".join(sorted(row["name"] for row in result.data[root]))

    return _kept


@pytest.fixture
def refused(run, schema):
    """``await refused(filter, root)``: the message *filter* is refused with."""

    async def _refused(filter_, root="loans", schema=schema):
        result = await run(schema, f"{{ {root}(filter: {filter_}) {{ name }} }}")
        assert result.errors, result.data
        return result.errors[0].message

    return _refused


def payments(aggregate):
    return f"{{ object: {{ payments: {{ aggregate: {{ {aggregate} }} }} }} }}"


def badges(aggregate):
    return f"{{ object: {{ badges: {{ aggregate: {{ {aggregate} }} }} }} }}"


def compare(field, tests):
    return f'{{ compare: {{ field: "{field}", {tests} }} }}'


def hop(relation, filter_):
    return f"{{ object: {{ {relation}: {filter_} }} }}"


def negated(filter_):
    return f"{{ not: {filter_} }}"


LATE = 'where: { field: { status: { exact: "late" } } }'


class AbstractTestFilterAggregate:
    @pytest.mark.parametrize(
        ("bounds", "names", "others"),
        [
            # A's payments total 30.50, B's 100, D's 300.25 and C's nothing.
            ("sum: { amount: { lte: 100 } }", "ABC", "D"),
            ("sum: { amount: { gt: 30.4, lt: 30.6 } }", "A", "BCD"),
            ("sum: { amount: { exact: 0 } }", "C", "ABD"),
            ("sum: { points: { gte: 5.5 } }", "AD", "BC"),
            ("sum: { points: { isNull: true } }", "", "ABCD"),
            ("avg: { points: { exact: 3 } }", "AB", "D"),
            ("avg: { points: { gt: 2.5, lt: 3.5 } }", "AB", "D"),
            ("avg: { amount: { lt: 20 } }", "A", "BD"),
            ("min: { points: { gte: 3 } }", "BD", "A"),
            ("max: { points: { lte: 5 } }", "AB", "D"),
            ("max: { points: { neq: 5 } }", "BD", "A"),
            ("max: { points: { inList: [5, 9] } }", "AD", "B"),
            ("max: { points: { notInList: [5, 9] } }", "B", "AD"),
            ("max: { points: { range: { start: 3, end: 5 } } }", "AB", "D"),
            ("max: { points: { isNull: true } }", "C", "ABD"),
            ("max: { points: { isNull: false } }", "ABD", "C"),
            ("max: { amount: { gt: 99.5 } }", "BD", "A"),
            ('min: { paidOn: { lte: "2026-01-30" } }', "A", "BD"),
            ('max: { paidOn: { inList: ["2026-01-31"] } }', "B", "AD"),
            ('max: { receivedAt: { gte: "2026-02-10T00:00:00" } }', "AD", "B"),
            (
                "max: { receivedAt: { range: "
                '{ start: "2026-02-01T00:00:00", end: "2026-02-11T00:00:00" } } }',
                "A",
                "BD",
            ),
            # Every bound has to hold.
            ("sum: { points: { gte: 5 } }, max: { points: { lt: 9 } }", "A", "BD"),
            ("max: { points: { gte: 5 }, amount: { gte: 21 } }", "D", "AB"),
        ],
    )
    async def test_each_function_and_its_negation(self, kept, bounds, names, others):
        """C, with nothing to take a least of, is in neither unless a bound says."""
        assert await kept(payments(bounds)) == names
        rest = await kept(negated(payments(bounds)))
        assert set(rest) - {"C"} == set(others) - {"C"}
        if "sum:" in bounds and "max:" not in bounds or "isNull" in bounds:
            assert rest == others

    async def test_no_value_passes_neither_a_bound_nor_its_negation(self, kept):
        least = payments("min: { points: { gte: 1 } }")
        assert "C" not in await kept(least)
        assert "C" not in await kept(negated(least))

    async def test_only_matching_rows_are_read(self, kept):
        assert await kept(payments(f"{LATE}, sum: {{ points: {{ gte: 1 }} }}")) == "AB"
        assert await kept(payments(f"{LATE}, sum: {{ points: {{ exact: 0 }} }}")) == (
            "CD"
        )
        assert await kept(payments(f"{LATE}, max: {{ points: {{ lte: 4 }} }}")) == "B"

    async def test_a_row_linked_twice_is_read_once(self, kept):
        assert await kept(badges("sum: { points: { exact: 10 } }")) == "A"
        assert await kept(badges("avg: { points: { exact: 5 } }")) == "A"
        assert await kept(badges("min: { points: { exact: 4 } }")) == "A"
        assert await kept(badges("sum: { points: { exact: 0 } }")) == "CD"
        where = 'where: { field: { name: { exact: "X" } } }'
        assert await kept(badges(f"{where}, sum: {{ points: {{ exact: 4 }} }}")) == "A"

    async def test_beyond_another_hop(self, kept):
        total = payments("sum: { points: { gte: 9 } }")
        assert await kept(hop("loans", total), "customers") == "Ben"
        # B renews A, C renews B; A and D renew nothing.
        six = payments("sum: { points: { exact: 6 } }")
        assert await kept(hop("previous", six)) == "B"
        assert await kept(negated(hop("previous", six))) == "ACD"
        assert await kept(hop("renewals", payments("sum: { points: { exact: 3 } }")))
        # What has no value under a hop is a miss there, so its negation matches.
        none = payments("max: { points: { gte: 1 } }")
        assert await kept(negated(hop("renewals", none))) == "BCD"

    async def test_within_the_where_of_a_count_and_of_another(self, kept):
        busy = payments("sum: { points: { gte: 3 } }")
        count = f"{{ count: {{ where: {busy}, exact: 2 }} }}"
        assert await kept(hop("loans", count), "customers") == "Ann"
        total = f"{{ aggregate: {{ where: {busy}, sum: {{ expected: {{ exact: 100 }} }} }} }}"
        assert await kept(hop("loans", total), "customers") == "Ben"

    async def test_hidden_rows_are_not_read(self, make_orm, models, narrow, kept):
        hidden = {models.Payment: ("name", "P5"), models.Badge: ("name", "X")}
        schema = make_schema(make_orm(), models, narrow, hidden)
        total = payments("sum: { points: { exact: 0 } }")
        assert await kept(total, schema=schema) == "CD"
        most = payments("max: { points: { gte: 1 } }")
        assert await kept(most, schema=schema) == "AB"
        six = badges("sum: { points: { exact: 6 } }")
        assert await kept(six, schema=schema) == "AB"

    async def test_back_to_the_same_table(self, make_orm, models, narrow, kept):
        total = "{ aggregate: { sum: { expected: { exact: %s } } } }"
        assert await kept(hop("renewals", total % 100)) == "A"
        assert await kept(hop("renewals", total % 10)) == "B"
        assert await kept(hop("renewals", hop("renewals", total % 10))) == "A"
        schema = make_schema(make_orm(), models, narrow, {models.Loan: ("name", "B")})
        assert await kept(hop("renewals", total % 0), schema=schema) == "ACD"

    async def test_median_needs_postgresql(self, refused):
        for relation in (payments, badges):
            message = await refused(relation("median: { points: { gte: 1 } }"))
            assert message == "median is supported on PostgreSQL, not sqlite."

    async def test_misplaced(self, refused):
        total = "{ aggregate: { sum: { expected: { gte: 1 } } } }"
        for filter_ in (total, negated(total), hop("renewals", negated(total))):
            assert "only valid directly under object.<relation>" in await refused(
                filter_
            )
        assert "only valid on a to-many relation" in await refused(
            hop("previous", total)
        )

    @pytest.mark.parametrize(
        "bounds",
        ["", LATE, "sum: {}", "sum: { points: {} }", "sum: { points: { gte: null } }"],
    )
    async def test_a_bound_is_needed(self, refused, bounds):
        assert "needs a bound on at least one of" in await refused(payments(bounds))

    async def test_a_test_is_needed_in_each_bound(self, refused):
        bounds = "sum: { points: { gte: 1 }, amount: {} }"
        assert "a test in each it is given" in await refused(payments(bounds))


class AbstractTestFilterCompare:
    @pytest.mark.parametrize(
        ("field", "tests", "names"),
        [
            # Dates.
            ("signedOn", 'exact: { field: "appliedOn" }', "A"),
            ("signedOn", 'neq: { field: "appliedOn" }', "BD"),
            ("signedOn", 'gt: { field: "appliedOn" }', "BD"),
            ("signedOn", 'gte: { field: "appliedOn" }', "ABD"),
            ("appliedOn", 'lt: { field: "signedOn" }', "BD"),
            ("appliedOn", 'lte: { field: "signedOn" }', "ABD"),
            # Numbers, of whichever type.
            ("amount", 'exact: { field: "expected" }', "B"),
            ("amount", 'neq: { field: "expected" }', "AD"),
            ("amount", 'gt: { field: "expected" }', "AD"),
            ("amount", 'gte: { field: "expected" }', "ABD"),
            ("expected", 'lt: { field: "amount" }', "AD"),
            ("expected", 'lte: { field: "amount" }', "ABD"),
            ("ratio", 'lt: { field: "expected" }', "ABD"),
            # Moved.
            ("signedOn", 'exact: { field: "appliedOn", plus: "P31D" }', "B"),
            ("signedOn", 'lte: { field: "appliedOn", plus: "P4W3D" }', "AB"),
            ("appliedOn", 'exact: { field: "signedOn", plus: "-P31D" }', "B"),
            ("openedAt", 'exact: { field: "openedAt", plus: "PT0S" }', "ABD"),
            ("openedAt", 'lt: { field: "openedAt", plus: "PT1S" }', "ABD"),
            ("openedAt", 'gt: { field: "openedAt", plus: "-P1D" }', "ABD"),
            ("amount", 'exact: { field: "expected", plus: 0.5 }', "A"),
            ("amount", 'lte: { field: "expected", plus: 1 }', "AB"),
            ("amount", 'exact: { field: "amount", plus: 0 }', "ABD"),
            ("amount", 'gte: { field: "expected", times: 1.5 }', "D"),
            ("expected", 'exact: { field: "amount", times: 1 }', "B"),
            ("amount", 'exact: { field: "expected", times: 2, plus: 50.25 }', "D"),
            ("ratio", 'gt: { field: "ratio", times: 0.5, plus: 1 }', "D"),
            ("expected", 'gt: { field: "expected", times: -1 }', "ABCD"),
            # A date is the start of its day: A opened then, B later that day.
            ("openedAt", 'exact: { field: "appliedOn", plus: "P30D" }', "A"),
            ("openedAt", 'gt: { field: "appliedOn", plus: "P30D" }', "BD"),
            ("openedAt", 'lte: { field: "appliedOn", plus: "P30DT12H30M" }', "A"),
            ("openedAt", 'lt: { field: "appliedOn", plus: "P30DT12H31M" }', "AB"),
            ("signedOn", 'gt: { field: "openedAt" }', "B"),
            ("signedOn", 'lte: { field: "openedAt", plus: "-P1D" }', "A"),
            ("signedOn", 'lt: { field: "signedOn", plus: "PT1H" }', "ABD"),
            # Text.
            ("status", 'exact: { field: "status" }', "ABC"),
            ("status", 'neq: { field: "name" }', "ABC"),
            # Every test has to hold.
            (
                "openedAt",
                'gte: { field: "signedOn" }, lte: { field: "signedOn", plus: "P1D" }',
                "D",
            ),
        ],
    )
    async def test_columns_of_one_row(self, kept, field, tests, names):
        assert await kept(compare(field, tests)) == names

    async def test_an_empty_column_passes_neither_way(self, kept):
        for filter_ in (
            compare("amount", 'gt: { field: "expected" }'),
            compare("expected", 'neq: { field: "amount" }'),
            compare("signedOn", 'exact: { field: "appliedOn" }'),
        ):
            both = await kept(filter_) + await kept(negated(filter_))
            assert "".join(sorted(both)) == "ABD"

    async def test_beyond_a_hop(self, kept):
        same_day = compare("receivedAt", 'gt: { field: "paidOn" }')
        assert await kept(hop("payments", same_day)) == "AB"
        assert await kept(negated(hop("payments", same_day))) == "CD"
        over = compare("amount", 'gt: { field: "expected" }')
        assert await kept(hop("previous", over)) == "B"
        assert await kept(negated(hop("previous", over))) == "ACD"
        # A renewed loan with no amount is a miss, however it is asked.
        assert await kept(hop("renewals", negated(over))) == "A"

    @pytest.mark.parametrize(
        ("filter_", "message"),
        [
            (compare("signedOn", 'gt: { field: "amount" }'), "a date against a number"),
            (compare("status", 'exact: { field: "expected" }'), "a text against a num"),
            (compare("status", 'gt: { field: "name" }'), "text by exact and neq only"),
            (compare("amount", 'gt: { field: "expected", plus: "P1D" }'), "adds a dur"),
            (compare("signedOn", 'gt: { field: "openedAt", plus: 1 }'), "adds a durat"),
            (compare("status", 'exact: { field: "name", plus: 1 }'), "adds a duration"),
            (compare("signedOn", 'gt: { field: "openedAt", times: 2 }'), "multiplies"),
            (compare("signedOn", "gt: null"), "needs at least one of exact"),
            (compare("amount", "gt: {}"), "one of field and outer"),
            (
                compare("amount", 'gt: { field: "amount", outer: { field: "id" } }'),
                "one of field and outer",
            ),
            (compare("nope", 'gt: { field: "amount" }'), "has no column 'nope'"),
            (compare("amount", 'gt: { field: "nope" }'), "has no column 'nope'"),
            (compare("payments", 'gt: { field: "amount" }'), "no column 'payments'"),
            (compare("amount", 'gt: { field: "signed_on" }'), "no column 'signed_on'"),
        ],
    )
    async def test_refused(self, refused, filter_, message):
        assert message in await refused(filter_)

    @pytest.mark.parametrize(
        "shift",
        ['"P1M"', '"P1Y"', '"P"', '"PT"', '"P1DT"', '"30"', "true", '"P99999999D"'],
    )
    async def test_what_is_no_shift_is_refused(self, refused, shift):
        moved = compare("signedOn", f'gt: {{ field: "appliedOn", plus: {shift} }}')
        assert "neither a number nor an ISO 8601 duration" in await refused(moved)


LATER = compare("receivedAt", 'gt: { outer: { field: "openedAt" } }')


class AbstractTestFilterCompareOuter:
    async def test_the_row_a_hop_came_from(self, kept):
        """A and D were paid after they opened, and B the moment it did."""
        assert await kept(hop("payments", LATER)) == "AD"
        assert await kept(negated(hop("payments", LATER))) == "BC"
        # A's first payment came before, B's was not after, and one has no date.
        assert await kept(hop("payments", negated(LATER))) == "AB"
        same = compare("status", 'exact: { outer: { field: "status" } }')
        assert await kept(hop("payments", same)) == "AB"

    async def test_moved(self, kept):
        soon = compare(
            "receivedAt", 'lt: { outer: { field: "openedAt" }, plus: "P1D" }'
        )
        assert await kept(hop("payments", soon)) == "ABD"
        month = compare("paidOn", 'gt: { outer: { field: "appliedOn" }, plus: "P30D" }')
        assert await kept(hop("payments", month)) == "AD"
        half = compare("amount", 'gte: { outer: { field: "expected" }, times: 0.5 }')
        assert await kept(hop("payments", half)) == "BD"

    async def test_across_a_to_one(self, kept):
        grew = compare("amount", 'gt: { outer: { field: "amount" } }')
        assert await kept(hop("previous", grew)) == "B"
        assert await kept(negated(hop("previous", grew))) == "ACD"

    async def test_two_rows_out_through_the_same_table(self, kept):
        """Another loan of the same customer signed before this one."""
        earlier = compare("signedOn", 'lt: { outer: { field: "signedOn", up: 2 } }')
        # From a loan to the one it renews, and on to the renewals of that.
        siblings = hop("previous", hop("renewals", earlier))
        assert await kept(siblings) == ""
        both = compare("id", 'exact: { outer: { field: "id", up: 2 } }')
        assert await kept(hop("previous", hop("renewals", both))) == "BC"
        # A's renewal B is renewed by C: neither is A, and each has a later id.
        chain = compare(
            "id",
            'gt: { outer: { field: "id" } }, neq: { outer: { field: "id", up: 2 } }',
        )
        assert await kept(hop("renewals", hop("renewals", chain))) == "A"
        back = compare(
            "id",
            'lt: { outer: { field: "id" } }, exact: { outer: { field: "id", up: 2 } }',
        )
        assert await kept(hop("renewals", hop("previous", back))) == "AB"

    async def test_two_rows_out_past_a_negation(self, kept):
        """Customers no loan of whom was paid by a row with a lesser id."""
        less = compare("id", 'lt: { outer: { field: "id", up: 2 } }')
        assert await kept(hop("loans", hop("payments", less)), "customers") == ""
        more = compare("id", 'gt: { outer: { field: "id", up: 2 } }')
        unpaid = hop("loans", negated(hop("payments", more)))
        assert await kept(unpaid, "customers") == "Ben"

    async def test_within_the_where_of_a_count(self, kept):
        count = "{ count: { where: %s, %s } }"
        assert await kept(hop("payments", count % (LATER, "exact: 1"))) == "AD"
        assert await kept(hop("payments", count % (LATER, "exact: 0"))) == "BC"
        assert await kept(hop("payments", count % (LATER, "gte: 1, lte: 1"))) == "AD"
        same = compare("points", 'lte: { outer: { field: "expected" }, times: 0.04 }')
        assert await kept(hop("badges", count % (same, "exact: 1"))) == "A"

    async def test_within_the_where_of_an_aggregate(self, kept):
        total = (
            f"{{ aggregate: {{ where: {LATER}, sum: {{ points: {{ exact: %s }} }} }} }}"
        )
        assert await kept(hop("payments", total % 5)) == "A"
        assert await kept(hop("payments", total % 0)) == "BC"
        same = compare("points", 'lte: { outer: { field: "expected" }, times: 0.04 }')
        four = (
            f"{{ aggregate: {{ where: {same}, sum: {{ points: {{ exact: 4 }} }} }} }}"
        )
        assert await kept(hop("badges", four)) == "A"

    async def test_beside_other_conditions_on_the_row(self, kept):
        late = '{ field: { status: { exact: "late" } } }'
        assert await kept(hop("payments", f"{{ all: [{late}, {LATER}] }}")) == "A"
        assert await kept(hop("payments", f"{{ any: [{late}, {LATER}] }}")) == "ABD"

    @pytest.mark.parametrize(
        ("beside", "names"),
        [
            (hop("previous", "{ isNull: true }"), "AnnBen"),
            (hop("previous", "{ isNull: false }"), ""),
            (hop("previous", "{ field: { id: { exact: 1 } } }"), ""),
            (hop("previous", '{ field: { name: { exact: "A" } } }'), ""),
            (negated(hop("previous", '{ field: { name: { exact: "A" } } }')), "AnnBen"),
            (hop("renewals", "{ isNull: false }"), "Ann"),
            (hop("renewals", '{ field: { name: { exact: "B" } } }'), "Ann"),
            (hop("payments", "{ count: { gte: 2 } }"), "Ann"),
            (hop("previous", "{ all: [] }"), "AnnBen"),
        ],
    )
    async def test_beside_other_hops(self, kept, beside, names):
        """Where the row a hop leads to is itself asked about its relations."""
        inner = f"{{ all: [{beside}, {hop('payments', LATER)}] }}"
        assert await kept(hop("loans", inner), "customers") == names

    async def test_scope_holds_on_every_row(self, make_orm, models, narrow, kept):
        schema = make_schema(
            make_orm(), models, narrow, {models.Payment: ("name", "P5")}
        )
        assert await kept(hop("payments", LATER), schema=schema) == "A"
        count = f"{{ count: {{ where: {LATER}, exact: 0 }} }}"
        assert await kept(hop("payments", count), schema=schema) == "BCD"
        schema = make_schema(make_orm(), models, narrow, {models.Loan: ("name", "A")})
        both = compare("id", 'exact: { outer: { field: "id", up: 2 } }')
        beyond = hop("previous", hop("renewals", both))
        assert await kept(beyond, schema=schema) == "C"

    @pytest.mark.parametrize(
        ("filter_", "message"),
        [
            (compare("id", 'gt: { outer: { field: "id" } }'), "only 0 object hop(s)"),
            (
                hop("payments", compare("id", 'gt: { outer: { field: "id", up: 2 } }')),
                "only 1 object hop(s)",
            ),
            (
                hop(
                    "payments",
                    compare("id", 'gt: { outer: { field: "id", up: 2147483647 } }'),
                ),
                "only 1 object hop(s)",
            ),
            (
                hop("payments", compare("id", 'gt: { outer: { field: "id", up: 0 } }')),
                "the least is 1",
            ),
            (
                hop("payments", compare("id", 'gt: { outer: { field: "points" } }')),
                "LoanFilter has no column 'points'",
            ),
            (
                hop("payments", compare("id", 'gt: { outer: { field: "openedAt" } }')),
                "a number against a datetime",
            ),
        ],
    )
    async def test_refused(self, refused, filter_, message):
        assert message in await refused(filter_)


class AbstractTestFilterColumnsFollowTheType:
    """An arm names no column its schema's own ``field`` does not offer."""

    async def test_a_hidden_column_cannot_be_read(
        self, make_orm, models, kept, refused
    ):
        schema = make_schema(make_orm(), models, show=("id", "name", "expected"))
        for filter_ in (
            compare("amount", 'gt: { field: "expected" }'),
            compare("expected", 'gt: { field: "amount" }'),
            hop("payments", compare("amount", 'gt: { outer: { field: "amount" } }')),
        ):
            message = await refused(filter_, schema=schema)
            assert message == "FcLoanFilter has no column 'amount' to compare."
        shown = hop("payments", compare("id", 'gt: { outer: { field: "expected" } }'))
        assert await kept(shown, schema=schema) == ""
        assert input_fields(schema, "FcLoanNumberBounds") == {"id", "expected"}
        assert input_fields(schema, "FcLoanExtremeBounds") == {"id", "expected"}

    def test_an_arm_left_with_no_column_is_dropped(self, make_orm, models):
        schema = make_schema(make_orm(), models, show=("payments",))
        assert "compare" not in input_fields(schema, "FcLoanFilter")
        assert "aggregate" not in input_fields(schema, "FcLoanFilter")
        assert "count" in input_fields(schema, "FcLoanFilter")

    def test_only_a_list_relation_gives_an_aggregate(self, schema):
        assert "aggregate" not in input_fields(schema, "FcCustomerFilter")
        assert "compare" in input_fields(schema, "FcCustomerFilter")
        assert input_fields(schema, "FcPaymentAggregateBounds") == {
            *("where", "sum", "avg", "median", "min", "max"),
        }
        assert input_fields(schema, "FcPaymentNumberBounds") == {
            "id",
            "amount",
            "points",
        }
        assert input_fields(schema, "FcPaymentExtremeBounds") == {
            *("id", "amount", "points", "paidOn", "receivedAt"),
        }

    def test_a_filter_offers_only_what_its_columns_can_be_asked(self, make_orm, models):
        words = make_orm().filter(models.Loan, include=["name", "status"])
        assert words._aggregate_type is None
        assert "compare" in words.__annotations__
        dates = make_orm().filter(models.Loan, include=["signed_on"])
        names = dates._aggregate_type.__annotations__
        assert set(names) == {"where", "min", "max"}
        nothing = make_orm().filter(models.Customer, include=["loans"])
        assert "compare" not in nothing.__annotations__

    def test_a_projected_filter_shares_the_bounds(self, orm, models):
        orm.filter(models.Payment)
        base = orm.filter(models.Loan)
        projected = orm.filter(models.Loan, project={"payments": {}})
        bounds = projected._aggregate_type
        assert bounds is not base._aggregate_type
        assert bounds._number_type is base._aggregate_type._number_type
        assert bounds.__annotations__["where"].__args__[0] is projected

    async def test_columns_are_named_as_the_schema_spells_them(
        self, make_orm, models, kept, refused
    ):
        config = StrawberryConfig(auto_camel_case=False)
        schema = make_schema(make_orm(), models, config=config)
        same = compare("signed_on", 'exact: { field: "applied_on" }')
        assert await kept(same, schema=schema) == "A"
        camel = compare("signedOn", 'exact: { field: "applied_on" }')
        assert "no column 'signedOn'" in await refused(camel, schema=schema)

    async def test_filter_fields_by_the_same_names_keep_them(
        self, orm, models, narrow, run
    ):
        @orm.filter_type(models.Payment)
        class PaymentFilter:
            name: auto

            @filter_field
            def compare(self, value: str, query):
                return narrow.exclude(query, models.Payment, "name", value)

            @filter_field
            def aggregate(self, value: str, query):
                return narrow.exclude(query, models.Payment, "name", value)

        @orm.type(models.Payment, name="FcPayment", filters=PaymentFilter)
        class PaymentType:
            name: auto

        @orm.type(models.Loan, name="FcLoan", filters=orm.filter(models.Loan))
        class LoanType:
            name: auto
            payments: list[PaymentType]

        @strawberry.type
        class Query:
            loans: list[LoanType] = orm.field.auto()

        schema = orm.schema(query=Query)
        for key in ("compare", "aggregate"):
            filter_ = hop("payments", f'{{ {key}: "P5" }}')
            result = await run(schema, f"{{ loans(filter: {filter_}) {{ name }} }}")
            assert result.errors is None, result.errors
            assert sorted(row["name"] for row in result.data["loans"]) == ["A", "B"]


def input_fields(schema, name):
    return set(schema._schema.type_map[name].fields)


class AbstractTestFilterColumnsBudget:
    async def test_each_bound_is_a_branch(self, make_orm, models, kept, refused):
        schema = make_schema(make_orm(max_filter_branches=2), models)
        two = "sum: { points: { gte: 9 } }, max: { points: { gte: 1 } }"
        assert await kept(payments(two), schema=schema) == "D"
        three = f"{two}, min: {{ points: {{ gte: 1 }} }}"
        assert "over 2 branches" in await refused(payments(three), schema=schema)
        name = '{ field: { status: { exact: "open" } } }'
        within = f"where: {{ any: [{name}, {name}] }}, sum: {{ points: {{ gte: 9 }} }}"
        assert "over 2 branches" in await refused(payments(within), schema=schema)

    async def test_each_test_is_a_value(self, make_orm, models, kept, refused):
        schema = make_schema(make_orm(max_in_list_size=2), models)
        two = 'gt: { field: "expected" }, lt: { field: "expected", plus: 1 }'
        assert await kept(compare("amount", two), schema=schema) == "A"
        three = f'{two}, neq: {{ field: "expected" }}'
        assert "over 2 values" in await refused(compare("amount", three), schema=schema)
        listed = payments("max: { points: { inList: [1, 2, 3] } }")
        assert "over 2 values" in await refused(listed, schema=schema)

    async def test_what_is_written_is_measured(self, make_orm, models, refused):
        schema = make_schema(make_orm(max_filter_value_length=20), models)
        long = compare("amount", f'gt: {{ field: "{"x" * 30}" }}')
        assert "characters of values" in await refused(long, schema=schema)

    async def test_an_aggregate_is_a_level(self, make_orm, models, kept, refused):
        late = payments(f"{LATE}, sum: {{ points: {{ gte: 1 }} }}")
        schema = make_schema(make_orm(max_filter_depth=2), models)
        assert await kept(late, schema=schema) == "AB"
        schema = make_schema(make_orm(max_filter_depth=1), models)
        assert "maximum depth of 1" in await refused(late, schema=schema)
