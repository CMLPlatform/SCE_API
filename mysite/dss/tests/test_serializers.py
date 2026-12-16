"""API serializers (serializers.py)."""
from django.core.exceptions import ValidationError
from django.test import TestCase

from mysite.utils import UncertainValue

from ..models import Experiment
from ..serializers import (
    ExperimentSerializer,
    McdaRequestSerializer,
    SupplyChainRequestSerializer,
    WeldingSetupSerializer,
)
from .helpers import TEST_EXPERIMENT, create_experiment, create_station, make_setup, setup_payload


class TestSerializers(TestCase):

    SUPPLY_CHAIN_BASE = {
        "weldLength": 600,
        "weldSpeed": 3,
        "country": "NL",
        "laserPowerkW": 5,
        "weldingStationPowerkW": 1,
        "materials": [
            {"name": "Steel sheets", "weight": 4, "transport_km": 200},
        ],
        "consumables": [
            {"name": "Argon", "flowRate": 10, "unit": "L/min", "transport_km": 100},
        ],
    }

    def supply_chain_payload(self, **overrides):
        return {**self.SUPPLY_CHAIN_BASE, **overrides}

    def test_supply_chain_process_lists(self):
        serializer = SupplyChainRequestSerializer(data=self.supply_chain_payload(
            preprocesses=[{"name": "alkaline_degreasing", "time": 12.5}],
            postprocesses=[{"name": "pickling", "time": 8}],
        ))

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(
            serializer.validated_data["preprocesses"],
            [{"name": "alkaline_degreasing", "time": UncertainValue(12.5)}],
        )
        self.assertEqual(
            serializer.validated_data["postprocesses"],
            [{"name": "pickling", "time": UncertainValue(8)}],
        )

    def test_supply_chain_process_fields_are_validated(self):
        for process in ({"name": "unknown_process", "time": 12},
                        {"name": "pickling", "time": [30, 10]},
                        {"name": "pickling", "time": -1}):
            with self.subTest(process=process):
                serializer = SupplyChainRequestSerializer(data=self.supply_chain_payload(
                    preprocesses=[process],
                ))
                self.assertFalse(serializer.is_valid())

    def test_supply_chain_process_time_accepts_ranges(self):
        serializer = SupplyChainRequestSerializer(data=self.supply_chain_payload(
            preprocesses=[{"name": "pickling", "time": [10, 30]}],
        ))

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(
            serializer.validated_data["preprocesses"][0]["time"],
            UncertainValue(10, 30),
        )

    def test_supply_chain_process_lists_default_to_empty(self):
        serializer = SupplyChainRequestSerializer(data=self.supply_chain_payload())

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["preprocesses"], [])
        self.assertEqual(serializer.validated_data["postprocesses"], [])

    def test_decision_matrix_scalars_are_normalized_to_uncertain_values(self):
        serializer = McdaRequestSerializer(data={
            "decision_matrix": {"a": {"criterion": 1}, "b": {"criterion": [2, 4]}},
            "directions": {"criterion": "max"},
            "scenario": "deterministic",
            "method": "promethee_like",
            "weight_mode": "equal",
            "groups": {"group": ["criterion"]},
            "group_weights": {"group": 1},
        })

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(
            serializer.validated_data["decision_matrix"]["a"]["criterion"],
            UncertainValue(1),
        )
        self.assertEqual(
            serializer.validated_data["decision_matrix"]["b"]["criterion"],
            UncertainValue(2, 4),
        )

    def test_promethee_requires_pair_thresholds(self):
        serializer = McdaRequestSerializer(data={
            "decision_matrix": {"a": {"criterion": 1}, "b": {"criterion": 2}},
            "directions": {"criterion": "max"},
            "scenario": "deterministic",
            "method": "promethee",
            "weight_mode": "equal",
            "groups": {"group": ["criterion"]},
            "thresholds": {"criterion": 1},
        })

        self.assertFalse(serializer.is_valid())

    def test_thresholds_are_percentages(self):
        data = {
            "decision_matrix": {"a": {"criterion": 1}, "b": {"criterion": 2}},
            "directions": {"criterion": "max"},
            "scenario": "deterministic",
            "method": "promethee",
            "weight_mode": "equal",
            "groups": {"group": ["criterion"]},
            "thresholds": {"criterion": [5, 20]},
            "veto_type": "hard",
            "veto_thresholds": {"criterion": 50},
        }
        serializer = McdaRequestSerializer(data=data)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["veto_thresholds"], {"criterion": 50})
        for field, value in [("thresholds", {"criterion": [5, 1500]}),
                             ("veto_thresholds", {"criterion": 1010}),
                             ("veto_thresholds", {"criterion": [10, 20]})]:
            serializer = McdaRequestSerializer(data={**data, field: value})
            self.assertFalse(serializer.is_valid(), value)
            self.assertIn(field, serializer.errors)

    def test_experiment_serializer_uses_snake_case(self):
        serializer = ExperimentSerializer(data=TEST_EXPERIMENT)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        self.assertEqual(data["experiment_id"], 402)
        self.assertEqual(data["weld_length"], 600)
        self.assertEqual(data["laser_power_kw"], 5)
        self.assertEqual(data["consumables"][0]["flow_rate"], 10)
        self.assertEqual(data["consumables"][0]["transport_mode"], "NA")
        self.assertEqual(data["materials"][0]["transport_mode"], "NA")
        self.assertEqual(data["quality_parameters"][0]["value"], 10.0)

        experiment = serializer.save()
        self.assertEqual(Experiment.objects.get().weld_speed, 3)
        self.assertEqual(serializer.data["experimentId"], experiment.pk)
        self.assertEqual(serializer.data["weldLength"], 600)

    def test_weld_station_serializer_uses_snake_case(self):
        station = create_station()
        station.refresh_from_db()

        self.assertEqual(station.max_power_kw, 8)
        self.assertEqual(station.laser_efficiency, 34)  # default
        self.assertEqual(station.n_operators, 3)  # default
        self.assertEqual(station.operator.name, "Example Manufacturer GmbH")

    def test_setup_serializer_stores_operation_data(self):
        serializer = WeldingSetupSerializer(data=setup_payload(
            create_experiment(), create_station(),
            preprocesses=[{"name": "pickling", "time": [10, 30]}],
        ))
        serializer.is_valid(raise_exception=True)
        setup = serializer.save()
        setup.refresh_from_db()

        self.assertEqual(setup.cycle_time, 250)
        self.assertEqual(setup.scrap_rate, 0.1)
        self.assertEqual(setup.productivity, [])  # default
        self.assertEqual(setup.preprocesses, [{"name": "pickling", "time": [10, 30]}])
        self.assertEqual(
            setup.as_kpi_input()["preprocesses"][0]["time"], UncertainValue(10, 30)
        )

    def test_weld_station_without_operator(self):
        station = create_station(operator=None)
        self.assertIsNone(station.operator)

    def test_setup_requires_station_power_above_laser_power(self):
        experiment = create_experiment(laserPowerkW=5)
        weak_station = create_station(maxPowerkW=5)
        strong_station = create_station(maxPowerkW=5.1)

        serializer = WeldingSetupSerializer(
            data=setup_payload(experiment, weak_station)
        )
        self.assertFalse(serializer.is_valid())
        with self.assertRaises(ValidationError):
            make_setup(experiment, weak_station).clean()

        serializer = WeldingSetupSerializer(
            data=setup_payload(experiment, strong_station)
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_setup_kpi_input_combines_experiment_station_and_setup(self):
        setup = make_setup(create_experiment(), create_station(), scrap_rate=0.2)
        data = setup.as_kpi_input()

        self.assertEqual(data["experiment_id"], 402)
        self.assertEqual(data["laser_power_kw"], 5)
        self.assertEqual(data["materials"][0]["name"], "Steel sheets")
        self.assertEqual(data["welding_station_power_kw"], 1)
        self.assertEqual(data["cycle_time"], 250)
        self.assertEqual(data["scrap_rate"], 0.2)
        self.assertEqual(data["operator"].name, "Example Manufacturer GmbH")
        self.assertEqual(data["preprocesses"], [])

    def test_setup_productivity_merges_with_station_productivity(self):
        station = create_station(productivity=[
            {"name": "efficiency", "value": "high", "target": "max"},
            {"name": "Machine saturation", "value": 0.7, "target": "max"},
        ])
        setup = make_setup(create_experiment(), station, productivity=[
            {"name": "Machine saturation", "value": 0.5, "target": "max"},
            {"name": "Production lead time", "value": 2, "target": "min"},
        ])

        productivity = {
            kpi["name"]: kpi["value"]
            for kpi in setup.as_kpi_input()["productivity"]
        }
        # The setup adds KPIs and overrules station KPIs with the same name
        self.assertEqual(productivity, {
            "efficiency": "high",
            "Machine saturation": 0.5,
            "Production lead time": 2,
        })
