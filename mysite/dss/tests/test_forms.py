"""UI forms (forms.py)."""
from django import forms
from django.test import TestCase

from ..forms import PercentField, PercentPairField, WeightsThresholdsForm
from ..models import Criterion, CritGroup, DecisionMatrix, McdaSession, WeldingSetup
from .helpers import create_experiment, create_station, make_user


class WeightFormTests(TestCase):
    def test_hierarchical_local_weights_per_group(self):
        session = McdaSession.objects.create(
            scenario="deterministic", method="simple", weight_mode="hierarchical", veto_type="no")
        g1 = CritGroup.objects.create(session=session, name="Economic")
        g2 = CritGroup.objects.create(session=session, name="Quality")
        CritGroup.objects.create(session=session, name="Empty")
        for name, group in [("a", g1), ("b", g1), ("c", g2)]:
            Criterion.objects.create(session=session, name=name, group=group, direction="min")
        form = WeightsThresholdsForm(session, {
            "group_weight_Economic": "1", "group_weight_Quality": "3",
            "local_weight_a": "1", "local_weight_b": "3", "local_weight_c": "2",
        })
        self.assertTrue(form.is_valid(), form.errors)
        form.save(session)
        self.assertEqual(session.local_weights, {"Economic": {"a": 0.25, "b": 0.75}, "Quality": {"c": 1.0}})
        self.assertEqual(session.group_weights, {"Economic": 0.25, "Quality": 0.75})
        self.assertEqual(set(session.build_config().groups), {"Economic", "Quality"})


class MissingValueFieldTests(TestCase):
    def test_productivity_takes_qualitative_values(self):
        from django import forms as django_forms
        from ..forms import QualitativeValueField
        field = QualitativeValueField()
        self.assertEqual(field.clean("Medium"), 0.5)
        self.assertEqual(field.clean("high"), 1.0)
        self.assertEqual(field.clean("0.3"), 0.3)
        self.assertEqual(field.clean("0.2, 0.8"), [0.2, 0.8])
        with self.assertRaises(django_forms.ValidationError):
            field.clean("great")

    def test_missing_productivity_cell_uses_the_qualitative_field(self):
        from ..forms import MissingValuesForm, QualitativeValueField
        experiment = create_experiment(experimentId=51)
        with_kpi = create_station(name="With")  # productivity: efficiency
        without = create_station(name="Without", productivity=[])
        session = McdaSession.objects.create(role="kam", user=make_user("kam-user"))
        group = CritGroup.objects.create(session=session, name="Productivity")
        Criterion.objects.create(session=session, group=group, name="efficiency",
                                 key="productivity:efficiency", source="kpi", direction="max")
        alts = []
        for station in (with_kpi, without):
            setup = WeldingSetup.objects.create(experiment=experiment, station=station, cycle_time=250,
                                                scrap_rate=0, recyclability="high")
            alts.append(DecisionMatrix.objects.create(session=session, name=str(station), setup=setup))
        form = MissingValuesForm(session)
        self.assertEqual(list(form.fields), [f"value_{session.criteria.get().pk}_{alts[1].pk}"])
        self.assertIsInstance(next(iter(form.fields.values())), QualitativeValueField)


class PercentFieldTests(TestCase):
    def test_single_percentage(self):
        field = PercentField(required=False)
        self.assertEqual(field.clean("5"), 5)
        self.assertEqual(field.clean("1000"), 1000)   # Up to 10x the best option
        self.assertEqual(field.clean(""), 0)
        for bad in ("1001", "-1"):
            with self.assertRaises(forms.ValidationError, msg=bad):
                field.clean(bad)

    def test_percentage_pair(self):
        field = PercentPairField(required=False)
        self.assertEqual(field.clean("3-15"), (3, 15))
        self.assertEqual(field.clean("3, 15"), (3, 15))
        self.assertEqual(field.clean("0-10"), (0, 10))
        self.assertEqual(field.clean(""), (0, 0))
        for bad in ("15-3", "5-1001", "-3-15", "5", "a-b"):
            with self.assertRaises(forms.ValidationError, msg=bad):
                field.clean(bad)

    def test_promethee_form_saves_pairs(self):
        session = McdaSession.objects.create(
            scenario="random", method="promethee", weight_mode="flat", veto_type="hard")
        group = CritGroup.objects.create(session=session, name="Economic")
        for name in ("a", "b"):
            Criterion.objects.create(session=session, name=name, group=group, direction="min")
        form = WeightsThresholdsForm(session, {
            "threshold_a": "3-15", "threshold_b": "", "veto_a": "40", "veto_b": "100",
        })
        self.assertTrue(form.is_valid(), form.errors)
        form.save(session)
        self.assertEqual(session.thresholds, {"a": (3, 15), "b": (0, 0)})
        self.assertEqual(session.veto_thresholds, {"a": 40, "b": 100})
        form = WeightsThresholdsForm(session, {"threshold_a": "20-5", "veto_a": "1001", "veto_b": "1"})
        self.assertFalse(form.is_valid())
        self.assertIn("threshold_a", form.errors)
        self.assertIn("veto_a", form.errors)
