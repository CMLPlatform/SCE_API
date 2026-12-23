"""Threshold kinds and defaults (dss.thresholds)."""
from django.test import SimpleTestCase, TestCase

from ..models import Criterion, CritGroup, DecisionMatrix, McdaSession
from ..thresholds import (
    BINARY, QUALITATIVE, QUANTITATIVE, criterion_kind, default_thresholds, ensure_thresholds, spread,
)


class DefaultThresholdTests(SimpleTestCase):
    def test_spread_includes_ranges(self):
        self.assertEqual(spread([10, [8, 14], None, 12]), 6)
        self.assertEqual(spread([None]), 0)

    def test_fractions_of_the_best_value(self):
        # min: the best is 10; 5 % = 0.5, 50 % = 5 (spread 30), veto 100 % = 10
        self.assertEqual(default_thresholds(QUANTITATIVE, [10, 40], "min"), {"q": 0.5, "p": 5, "v": 10})
        # max: the best is 40, so q 2, p 20, and a veto of 40 is beyond the spread: none
        self.assertEqual(default_thresholds(QUANTITATIVE, [10, 40], "max"), {"q": 2, "p": 20, "v": None})
        # q and p at most the spread
        self.assertEqual(default_thresholds(QUANTITATIVE, [100, 101], "max"), {"q": 1, "p": 1, "v": None})
        # A best value of 0: relative to the largest value
        self.assertEqual(default_thresholds(QUANTITATIVE, [0, 0.2], "min"), {"q": 0.01, "p": 0.1, "v": 0.2})
        self.assertEqual(default_thresholds(QUANTITATIVE, [0, 0], "min"), {"q": 0, "p": 0, "v": None})
        # target: the value closest to it
        self.assertEqual(default_thresholds(QUANTITATIVE, [8, 30], "10")["q"], 0.4)

    def test_binary_and_qualitative(self):
        self.assertEqual(default_thresholds(BINARY, [0, 1], "max"), {"q": 0, "p": 0, "v": None})
        self.assertEqual(default_thresholds(QUALITATIVE, [0, 1], "max"), {"q": 0, "p": 0, "v": 1})


class CriterionKindTests(TestCase):
    def test_kinds(self):
        session = McdaSession.objects.create(role="pd")
        group = CritGroup.objects.create(session=session, name="g")
        make = lambda key: Criterion.objects.create(session=session, group=group, name=key, key=key,
                                                    direction="max")
        self.assertEqual(criterion_kind(make("kpi:x"), {"type": "max"}), QUANTITATIVE)
        self.assertEqual(criterion_kind(make("dpp:y"), {"type": "binary"}), BINARY)
        self.assertEqual(criterion_kind(make("dpp:z"), {"type": "max", "field_type": "boolean"}), BINARY)
        self.assertEqual(criterion_kind(make("productivity:speed"), {"type": "max"}), QUALITATIVE)

    def test_ensure_thresholds_fills_only_the_missing(self):
        session = McdaSession.objects.create(role="pd", thresholds={"a": [1, 2]}, veto_thresholds={"a": 3})
        group = CritGroup.objects.create(session=session, name="g")
        for name in ("a", "b"):
            Criterion.objects.create(session=session, group=group, name=name, key=f"kpi:{name}",
                                     direction="min")
        DecisionMatrix.objects.create(session=session, name="A", values={"a": 1, "b": 10})
        DecisionMatrix.objects.create(session=session, name="B", values={"a": 5, "b": 40})
        ensure_thresholds(session)
        session.refresh_from_db()
        self.assertEqual(session.thresholds, {"a": [1, 2], "b": [0.5, 5]})
        self.assertEqual(session.veto_thresholds, {"a": 3, "b": 10})
