"""Supply chain and LCA helpers (lca.py)."""
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.test import TestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from dpp.models import (
    BackgroundProcess,
    Company,
    Facility,
    Process,
    ProductExchange,
    ProductionLine,
    ProductModel,
    Transport,
)

from ..lca import build_supply_chain, welding_process_gwp
from .helpers import create_experiment, create_station, make_setup, make_user


class TestBuildSupplyChain(TestCase):

    def setUp(self):
        self.user = User.objects.create_user(username="supply-chain-test")
        self.experiment = create_experiment()

    def validated_data(self, station_overrides: dict | None = None, **setup_overrides):
        station = create_station(**(station_overrides or {}))
        return make_setup(self.experiment, station, **setup_overrides).as_kpi_input()

    def test_builds_weld_station_line_and_input_exchanges(self):
        line = build_supply_chain(self.validated_data(), self.user)
        self.assertEqual(line.created_by, self.user)
        self.assertEqual(line.facility.operator.name, "Example Manufacturer GmbH")
        self.assertEqual(line.facility.country, "NL")
        self.assertEqual(line.final_product.model.unit, "pcs")

        process = Process.objects.get(production_line=line)
        self.assertEqual(process.functional_flow_id, line.final_product_id)
        self.assertAlmostEqual(process.amount, 0.9)
        exchanges = {
            (exchange.product.model.name, exchange.type): exchange
            for exchange in ProductExchange.objects.filter(process=process)
        }
        self.assertEqual(exchanges[("Steel sheets", "prod")].amount, 4)
        self.assertEqual(exchanges[("Argon", "cons")].product.model.unit, "m3")
        self.assertAlmostEqual(exchanges[("Argon", "cons")].amount, 1 / 30)
        self.assertAlmostEqual(
            exchanges[("Electricity, low voltage, grid mix NL", "ener")].amount,
            (200 * 5 / 0.34 + 250) / 3600,
        )

        transports = {
            transport.product.model.name: transport
            for transport in Transport.objects.filter(production_line=line)
        }
        self.assertEqual(transports["Steel sheets"].distance, 200)
        self.assertEqual(transports["Argon"].distance, 100)

    def test_process_service_exchanges_preserve_time_ranges(self):
        validated = self.validated_data(
            preprocesses=[
                {"name": "alkaline_degreasing", "time": [10, 20]},
            ],
            postprocesses=[
                {"name": "pickling", "time": 5},
            ],
        )

        line = build_supply_chain(validated, self.user)
        process = Process.objects.get(production_line=line)
        exchanges = {
            exchange.product.model.name: exchange
            for exchange in ProductExchange.objects.filter(
                process=process, type="serv"
            )
        }

        ranged = exchanges["alkaline_degreasing for steel"]
        self.assertEqual(ranged.amount, 15)
        self.assertEqual(ranged.uncertainty_type, "interval")
        self.assertEqual(ranged.minimum, 10)
        self.assertEqual(ranged.maximum, 20)
        certain = exchanges["pickling for steel"]
        self.assertEqual(certain.amount, 5)
        self.assertEqual(certain.uncertainty_type, "none")
        self.assertIsNone(certain.minimum)
        self.assertIsNone(certain.maximum)

    def test_creation_rolls_back_when_an_exchange_fails(self):
        with patch(
            "dss.lca.ProductExchange.save",
            side_effect=RuntimeError("exchange failed"),
        ):
            with self.assertRaisesRegex(RuntimeError, "exchange failed"):
                build_supply_chain(self.validated_data(), self.user)

        # Only the manufacturer created with the station remains
        self.assertEqual(Company.objects.count(), 1)
        self.assertEqual(Facility.objects.count(), 0)
        self.assertEqual(ProductModel.objects.count(), 0)
        self.assertEqual(ProductionLine.objects.count(), 0)

    def test_supply_chain_requires_an_authenticated_owner(self):
        with self.assertRaises(PermissionDenied):
            build_supply_chain(self.validated_data())

    def test_unknown_operator_is_used_when_missing(self):
        line = build_supply_chain(self.validated_data({"operator": None}), self.user)
        self.assertEqual(line.facility.operator.name, "Unknown company")

    def test_welding_setup_endpoint_rejects_anonymous_requests(self):
        response = APIClient().post(
            reverse("welding-setup"), {}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class LcaHelperTests(TestCase):
    def setUp(self):
        self.user = make_user("lca-user")
        experiment = create_experiment(experimentId=20)
        data = {**experiment.as_kpi_input(), "laser_efficiency": 34,
                "welding_station_power_kw": 2, "cycle_time": 300, "scrap_rate": 0.1,
                "preprocesses": [{"name": "pickling", "time": 5}], "postprocesses": []}
        self.data = data
        self.line = build_supply_chain(data, self.user)

    def test_facility_is_reused(self):
        line2 = build_supply_chain(self.data, self.user)
        self.assertEqual(line2.facility, self.line.facility)

    def test_welding_gwp_counts_only_energy_and_consumables(self):
        exchanges = ProductExchange.objects.filter(process_id__in=self.line.bop.values("pk"), direction="in")
        self.assertEqual({ex.type for ex in exchanges}, {"prod", "cons", "ener", "serv"})
        for i, ex in enumerate(exchanges):
            BackgroundProcess.objects.create(
                name=f"bg {i}", functional_flow=ex.product, database="testdb", db_code=f"c{i}",
            )
        lca = MagicMock(score=2.5)
        with patch("dpp.lca.setup_project"), \
             patch("bw2data.get_activity", side_effect=lambda key: key), \
             patch("dss.lca.LCA", return_value=lca) as lca_class, \
             patch("dss.lca.gwp_method", return_value=("EF v3.1", "climate change")):
            result = welding_process_gwp(self.line)
        self.assertEqual(result, 2.5)
        demand = lca_class.call_args.args[0]
        expected = {
            ("testdb", f"c{i}"): ex.amount
            for i, ex in enumerate(exchanges) if ex.type in ("ener", "cons")
        }
        self.assertEqual(demand, expected)
