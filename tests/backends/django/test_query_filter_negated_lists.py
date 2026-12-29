"""``not:`` around ``inList`` and ``notInList`` (Django)."""

from tests.abstract.query_filter_negated_lists import AbstractTestNegatedLists
from tests.backends.django.test_filter_to_one_presence import models, orm, run

__all__ = ["models", "orm", "run"]


class TestNegatedLists(AbstractTestNegatedLists):
    pass
