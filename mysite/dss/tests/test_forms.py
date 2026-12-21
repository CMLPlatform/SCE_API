"""UI forms (forms.py)."""
from django import forms
from django.test import TestCase

from ..forms import MissingValuesForm, PercentField, SamplingConfigForm, WeightsThresholdsForm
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

    def test_promethee_form_saves_pairs(self):
        session = McdaSession.objects.create(
            scenario="random", method="promethee", weight_mode="flat", veto_type="hard")
        group = CritGroup.objects.create(session=session, name="Economic")
        for name in ("a", "b"):
            Criterion.objects.create(session=session, name=name, group=group, direction="min")
        form = WeightsThresholdsForm(session, {
            "indifference_a": "3", "preference_a": "15", "veto_a": "40", "veto_b": "100",
        })
        self.assertTrue(form.is_valid(), form.errors)
        form.save(session)
        self.assertEqual(session.thresholds, {"a": (3, 15), "b": (0, 0)})
        self.assertEqual(session.veto_thresholds, {"a": 40, "b": 100})

    def test_thresholds_must_increase(self):
        session = McdaSession.objects.create(
            scenario="random", method="promethee", weight_mode="flat", veto_type="hard")
        group = CritGroup.objects.create(session=session, name="Economic")
        for name in ("a", "b"):
            Criterion.objects.create(session=session, name=name, group=group, direction="min")
        form = WeightsThresholdsForm(session, {
            "indifference_a": "20", "preference_a": "5", "veto_a": "1001",
            "indifference_b": "5", "preference_b": "20", "veto_b": "10",
        })
        self.assertFalse(form.is_valid())
        self.assertIn("preference_a", form.errors)   # below indifference
        self.assertIn("veto_a", form.errors)         # above 1000%
        self.assertIn("veto_b", form.errors)         # below preference
        self.assertNotIn("indifference_a", form.errors)

    def test_fields_follow_the_setup(self):
        session = McdaSession.objects.create(
            scenario="random", method="promethee_like", weight_mode="flat", veto_type="no")
        group = CritGroup.objects.create(session=session, name="Economic")
        Criterion.objects.create(session=session, name="a", group=group, direction="min")
        self.assertEqual(list(WeightsThresholdsForm(session).fields), ["indifference_a"])
        form = WeightsThresholdsForm(session, {"indifference_a": "7"})
        self.assertTrue(form.is_valid(), form.errors)
        form.save(session)
        self.assertEqual(session.thresholds, {"a": 7})

    def test_initial_values_take_the_shape_of_the_fields(self):
        session = McdaSession.objects.create(
            scenario="bounded", method="promethee_like", weight_mode="flat", veto_type="no")
        group = CritGroup.objects.create(session=session, name="Economic")
        for name in ("a", "b"):
            Criterion.objects.create(session=session, name=name, group=group, direction="min")
        form = WeightsThresholdsForm(session)
        form.initial_from({"criterion_weights": {"a": 0.4, "b": [0.2, 0.6], "gone": 1},
                           "thresholds": {"a": [5, 20], "b": 3}})
        self.assertEqual(form.initial, {
            "local_weight_a": [0.4, 0.4], "local_weight_b": [0.2, 0.6],  # Ranges
            "indifference_a": 5, "indifference_b": 3,                     # No preference field
        })
        self.assertEqual(form["local_weight_b"].value(), "0.2, 0.6")  # For the hidden input
        self.assertIn('value="0.2, 0.6"', str(form["local_weight_b"]))


class MissingValuesFormTests(TestCase):
    def test_one_criterion(self):
        session = McdaSession.objects.create(role="pd")
        group = CritGroup.objects.create(session=session, name="Other")
        a = Criterion.objects.create(session=session, name="a", group=group, direction="min",
                                     source="manual", key="manual:a")
        b = Criterion.objects.create(session=session, name="b", group=group, direction="min",
                                     source="manual", key="manual:b")
        alt = DecisionMatrix.objects.create(session=session, name="Alt 1")
        self.assertEqual(len(MissingValuesForm(session).fields), 2)
        form = MissingValuesForm(session, {f"value_{a.pk}_{alt.pk}": "2"}, criterion=a)
        self.assertEqual(list(form.fields), [f"value_{a.pk}_{alt.pk}"])
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        alt.refresh_from_db()
        self.assertEqual(alt.values, {"a": 2})
        self.assertNotIn("b", alt.values)


class SamplingFormTests(TestCase):
    def test_ranks_only_for_ordered_scenarios(self):
        session = McdaSession.objects.create(
            scenario="bounded", method="simple", weight_mode="group", veto_type="no")
        group = CritGroup.objects.create(session=session, name="Economic")
        Criterion.objects.create(session=session, name="a", group=group, direction="min")
        expected = {"bounded": [], "deterministic": [], "random": [],
                    "ordered": ["group_rank_Economic"], "bounded_ordered": ["group_rank_Economic"]}
        for scenario, ranks in expected.items():
            session.scenario = scenario
            form = SamplingConfigForm(session)
            self.assertEqual([name for name in form.fields if name != "n_samples"], ranks, scenario)
