"""Model validation and lifecycle (models.py)."""
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from ..models import McdaSession, ResultPlot, Results, WeldingSetup
from ..serializers import WeldingSetupSerializer
from .helpers import create_experiment, create_station, make_user, setup_payload


class SetupCycleTimeTests(TestCase):
    """A cycle cannot be shorter than the welding: weld length / weld speed."""

    def setUp(self):
        self.experiment = create_experiment(experimentId=50)  # 600 mm at 3 mm/s: 200 s
        self.station = create_station(name="Line Z")

    def test_model_validation(self):
        from django.core.exceptions import ValidationError
        setup = WeldingSetup(experiment=self.experiment, station=self.station,
                             cycle_time=150, scrap_rate=0, recyclability="high")
        with self.assertRaises(ValidationError) as caught:
            setup.full_clean()
        self.assertIn("cycle_time", caught.exception.message_dict)
        setup.cycle_time = 200
        setup.full_clean()

    def test_api_rejects_short_cycle(self):
        from ..serializers import WeldingSetupSerializer
        from .helpers import setup_payload
        serializer = WeldingSetupSerializer(data=setup_payload(self.experiment, self.station, cycleTime=150))
        self.assertFalse(serializer.is_valid())
        self.assertIn("cycleTime", serializer.errors)

    def test_empty_cycle_time_is_welding_time(self):
        setup = WeldingSetup(experiment=self.experiment, station=self.station,
                             cycle_time=None, scrap_rate=0, recyclability="high")
        setup.full_clean()
        self.assertEqual(setup.effective_cycle_time, 200)
        self.assertEqual(setup.as_kpi_input()["cycle_time"], 200)
        setup.cycle_time = 250
        self.assertEqual(setup.as_kpi_input()["cycle_time"], 250)

    def test_api_cycle_time_optional(self):
        payload = setup_payload(self.experiment, self.station)
        payload.pop("cycleTime", None)
        serializer = WeldingSetupSerializer(data=payload)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertIsNone(serializer.save().cycle_time)


class ResultsExpiryTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.client.force_login(self.user)
        self.session = McdaSession.objects.create(
            role="pd", user=self.user, status=McdaSession.Status.COMPLETE
        )
        self.results = Results.objects.create(session=self.session, title="Test")
        ResultPlot.objects.create(results=self.results, name="ranking", svg="<svg></svg>")

    def plot_url(self):
        return reverse("mcda-plot", kwargs={"token": self.session.token, "plot_name": "ranking"})

    def age(self, days):
        Results.objects.filter(pk=self.results.pk).update(
            computed_at=timezone.now() - timedelta(days=days))

    def test_fresh_results_are_served(self):
        page = self.client.get(reverse("results", kwargs={"token": self.session.token}))
        self.assertContains(page, self.plot_url())
        plot = self.client.get(self.plot_url())
        self.assertEqual(plot.status_code, 200)
        self.assertEqual(plot["Content-Type"], "image/svg+xml")
        self.assertEqual(Results.delete_expired(), 0)

    def test_expired_results_are_hidden_and_deleted(self):
        self.age(Results.LIFETIME.days + 1)
        self.assertEqual(self.client.get(reverse("results", kwargs={"token": self.session.token})).status_code, 404)
        self.assertEqual(self.client.get(self.plot_url()).status_code, 404)
        self.assertEqual(Results.delete_expired(), 1)
        self.assertFalse(ResultPlot.objects.exists())
        self.session.refresh_from_db()
        self.assertEqual(self.session.status, McdaSession.Status.CALCULATED)
