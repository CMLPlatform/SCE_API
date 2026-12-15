"""REST API endpoints (views.py)."""
from django.contrib.auth.models import User
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from dpp.models import ProductionLine

from ..models import Experiment, McdaSession, WeldingSetup, WeldStation
from .helpers import TEST_EXPERIMENT, TEST_STATION, create_experiment, create_station, setup_payload


class TestWeldingSetupEndpoints(APITestCase):

    def test_create_endpoints_return_ids(self):
        response = self.client.post(
            reverse("experiment-create"), TEST_EXPERIMENT, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(Experiment.objects.filter(pk=response.data["experimentId"]).exists())

        self.assertEqual(response.data["materials"][0]["name"], "Steel sheets")

        response = self.client.post(
            reverse("weld-station-create"), TEST_STATION, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(WeldStation.objects.filter(pk=response.data["id"]).exists())

    def test_setup_kpi_view(self):
        user = User.objects.create_user(username="kam")
        self.client.force_authenticate(user)
        experiment, station = create_experiment(), create_station()

        response = self.client.post(
            reverse("welding-setup"),
            setup_payload(experiment, station,
                          preprocesses=[{"name": "pickling", "time": [10, 30]}]),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        setup = WeldingSetup.objects.get(pk=response.data["setup_id"])
        self.assertEqual(setup.station, station)
        self.assertEqual(setup.preprocesses, [{"name": "pickling", "time": [10, 30]}])
        self.assertEqual(response.data["kpis"]["Scrap rate"], 0.1)
        self.assertEqual(response.data["kpis"]["strength"], 10.0)
        self.assertTrue(
            ProductionLine.objects.filter(pk=response.data["chain_id"]).exists()
        )

    def test_setup_kpi_view_rejects_underpowered_station(self):
        self.client.force_authenticate(User.objects.create_user(username="kam"))
        response = self.client.post(
            reverse("welding-setup"),
            setup_payload(create_experiment(), create_station(maxPowerkW=4)),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(WeldingSetup.objects.count(), 0)

    def test_kam_comparison_accepts_setup_pairs(self):
        experiment = create_experiment()
        pairs = [
            setup_payload(experiment, create_station()),
            setup_payload(
                create_experiment(experimentId=403), create_station(), scrapRate=0.2
            ),
        ]

        response = self.client.post(reverse("kam-init"), pairs, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        session = McdaSession.objects.get(token=response.data["session_id"])
        names = set(session.alternatives.values_list("name", flat=True))
        self.assertEqual(names, {"Welding station #402", "Welding station #403"})
        self.assertEqual(WeldingSetup.objects.count(), 0)  # not stored

    def test_pd_comparison_returns_session_id(self):
        import json
        from django.conf import settings
        examples = settings.BASE_DIR / "dss" / "examples" / "pd_experiments.json"
        payload = json.loads(examples.read_text(encoding="utf-8"))

        response = self.client.post(reverse("pd-init"), payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        session = McdaSession.objects.get(token=response.data["session_id"])
        self.assertEqual(session.role, "pd")
        self.assertEqual(session.alternatives.count(), len(payload))

    def test_kam_comparison_rejects_underpowered_station(self):
        pairs = [setup_payload(create_experiment(), create_station(maxPowerkW=1))]
        response = self.client.post(reverse("kam-init"), pairs, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class McdaCalculationViewTest(APITestCase):
    def setUp(self):
        self.client = APIClient()
        self.url = reverse('mcda')  # Access to McdaCalculationView
        self.valid_payload = {
            "decision_matrix": {
                "alt1": {"crit1": 10,     "crit2": 20},
                "alt2": {"crit1": (8, 9), "crit2": 25},
            },
            "directions": {"crit1": "max", "crit2": "min"},
            "scenario": "ordered",
            "method": "promethee",
            "weight_mode": "hierarchical",
            "groups": {"group1": ["crit1", "crit2"]},
            "group_weights": {"group1": 1.0},
            "local_weights": {"group1": {"crit1": 0.4, "crit2": 0.6}},
            "crit_weights": {"crit1": 0.6, "crit2": 0.4},
            "thresholds": {"crit1": (0.5, 5), "crit2": (1, 6)},
            "veto_type": "soft",
            "veto_thresholds": {"crit1": 6, "crit2": 7},
            "penalty_factor": 0.5,
            "n_samples": 100,
            "alpha": 0.5,
            "alpha_group": 1,
            "alpha_local": 1.5,
            "group_ranks": {"group1": 1},
            "local_ranks": {"group1": {"crit1": 2, "crit2": 1}},
            "crit_ranks": {"crit1": 1, "crit2": 2},
        }
        self.invalid_payload = {
            "decision_matrix": {
                "alt1": {"crit1": 10,     "crit2": 20},
                "alt2": {"crit1": (8, 9), "crit3": 25},
            },
            "directions": {"crit1": 12, "crit2": "low"},
            "scenario": "bounded",
            "method": "promethee",
            "weight_mode": "hierarchical",
            "groups": {"group1": ["crit1", "crit2"], "group2": ["crit3"]},
            "group_weights": {"group1": 0.7},
            "local_weights": {"group1": {"crit1": 0.8, "crit2": 0.6}},
            "crit_weights": {"crit1": 0.6, "crit2": 0.4},
            "thresholds": {"crit1": (5, 0.5), "crit2": (1, 6)},
            "veto_type": "true",
            "veto_thresholds": {"crit1": 6, "crit2": 7},
            "group_ranks": {"group1": "1"},
            "local_ranks": {"group1": {"crit1": ["nonsense"]}},
            "crit_ranks": {"crit1": 1, "crit2": 2},
        }
        # alt1 is better by 10-20 % on crit1 (preference threshold 5 %) and by 25 % on
        # crit2 (6 %), so it is fully preferred whatever the weights: net flows are +-1.
        self.expected_result = {
            'alt1': {'score': 1.0, 'rank': 1.0},
            'alt2': {'score': -1.0, 'rank': 2.0},
        }

    def test_valid_post_request(self):
        response = self.client.post(
            self.url, data=self.valid_payload, format='json'
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertListEqual(list(response.data.keys()), ["alt1", "alt2"])
        self.assertDictEqual(response.data, self.expected_result)

    def test_invalid_post_request(self):
        response = self.client.post(
            self.url, data=self.invalid_payload, format='json'
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertListEqual(
            list(response.data.keys()),
            ["directions", "thresholds", "veto_type", "local_ranks"]
        )


class SessionTokenTests(APITestCase):
    """MCDA sessions are reached through a random token, not a counter."""

    def test_links_use_token(self):
        from ..models import McdaSession
        session = McdaSession.objects.create()
        url = reverse("results", kwargs={"token": session.token})
        self.assertIn(str(session.token), url)
        self.assertNotIn(f"/dss/{session.pk}/", url)

    def test_unknown_token_is_not_found(self):
        import uuid
        response = self.client.get(f"/dss/results/{uuid.uuid4()}/")
        self.assertEqual(response.status_code, 404)
