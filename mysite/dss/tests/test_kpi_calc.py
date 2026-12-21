"""KPI calculations (kpi_calc.py). The pytest-style tests need pytest-django."""
from unittest.mock import patch

from django.test import TestCase
import pandas as pd
import pytest

from ..kpi_calc import _build_sections, calculate_experiment_kpis, calculate_kpis, format_number, lookup
from ..models import Criterion, DecisionMatrix, McdaSession
from .helpers import create_experiment


@pytest.fixture
def material_data_df():
    return pd.DataFrame(
        {"price": [10.0, 5.0, 5.0], "CO2eq": [2.0, 1.0, 1.0]},
        index=pd.Index(["Argon", "Steel", "Steel sheets"], name="material"),
    )


@pytest.fixture(autouse=True)
def patched_material_data(material_data_df):
    """Auto-applied so every test sees a controlled material_data table."""
    with patch("dss.kpi_calc.material_data", material_data_df):
        yield material_data_df


@pytest.fixture
def country_data_df():
    return pd.DataFrame(
        {
            "wages": [30.0, 0.0, 20.0],
            "electricity_price": [0.25, 0.23, 0.15],
            "electricity_CO2eq": [0.4, 0.4, 0.6],
        },
        index=pd.Index(["NL", "DE", "?"], name="country"),
    )


@pytest.fixture(autouse=True)
def patched_country_data(country_data_df):
    """Auto-applied so every test sees a controlled country_data table."""
    with patch("dss.kpi_calc.country_data", country_data_df):
        yield country_data_df


@pytest.fixture
def pd_experiment():
    return {
        "experiment_id": 1,
        "country": "NL",
        "weld_length": 600,
        "weld_speed": 3.0,
        "laser_power_kw": 5.0,
        "laser_efficiency": 100,
        "welding_station_power_kw": 1.0,
        "n_operators": 3,
        "consumables": [
            {"name": "Argon", "unit": "L/min", "flow_rate": 10.0},
        ],
        "quality_parameters": [
            {"name": "Tensile strength", "value": 450, "target": "max"},
        ],
    }


@pytest.fixture
def kam_experiment(pd_experiment):
    exp = pd_experiment
    exp.update({
        "cycle_time": 250.0,
        "scrap_rate": 0.1,
        "maintenance_costs": 1000.0,
        "recyclability": 0.8,
        "capex": 1000000,
        "materials": [
            {"name": "Steel", "weight": 4.0},
        ],
        "productivity": [
            {"name": "Machine saturation", "value": 0.7, "target": "max"},
            {"name": "Process automation level", "value": "medium", "target": "max"},
        ],
    })
    return exp


class TestLookup:

    def test_returns_value_for_known_country(self, country_data_df):
        assert lookup("wages", "NL") == 30.0

    def test_falls_back_to_default_for_unknown_country(self, country_data_df):
        assert lookup("wages", "XX") == 20.0

    def test_falls_back_to_default_when_value_is_false(self, country_data_df):
        assert lookup("wages", "DE") == 20.0


class TestCalculateExperimentKpisPd:

    def test_pd_kpi_results(self, pd_experiment):
        result = calculate_experiment_kpis(pd_experiment, "pd")

        assert set(result.keys()) == {
            "Process energy use",
            "Operating costs",
            "Process carbon footprint",
            "Tensile strength",
        }

        assert result["Tensile strength"] == 450
        assert result["Operating costs"] > 0
        assert result["Process energy use"] > 0
        assert result["Process carbon footprint"] > 0

        # PD yield_rate == 1, cycle_time == processing_time, so process energy
        # use should equal (processing_time * (laser + welding station kW)) / 3600.
        processing_time = pd_experiment["weld_length"] / pd_experiment["weld_speed"]
        expected_energy = (
            pd_experiment["laser_power_kw"] + pd_experiment["welding_station_power_kw"]
        ) * processing_time / 3600
        assert result["Process energy use"] == pytest.approx(expected_energy)

    def test_unrecognised_consumable_unit_raises(self, pd_experiment):
        pd_experiment["consumables"][0]["unit"] = "bogus/min"

        with pytest.raises(RuntimeError, match="Cannot process unit 'bogus'"):
            calculate_experiment_kpis(pd_experiment, "pd")

    def test_unrecognised_material_raises(self, pd_experiment):
        pd_experiment["consumables"][0]["name"] = "Unobtainium"

        with pytest.raises(RuntimeError, match="Material 'Unobtainium' not recognised"):
            calculate_experiment_kpis(pd_experiment, "pd")


class TestCalculateExperimentKpisKam:

    def test_returns_expected_keys(self, kam_experiment):
        result = calculate_experiment_kpis(kam_experiment, "kam")

        expected = {
            "Process energy use", "Operating costs", "Process carbon footprint",
            "Tensile strength", "Maintenance costs", "Scrap rate",
            "Recyclability", "Production cycle time", "Total production costs",
            "Product carbon footprint", "Machine saturation",
            "Process automation level",
        }
        assert set(result.keys()) == expected

        assert result["Maintenance costs"] == kam_experiment["maintenance_costs"]
        assert result["Scrap rate"] == kam_experiment["scrap_rate"]
        assert result["Recyclability"] == kam_experiment["recyclability"]
        assert result["Production cycle time"] == kam_experiment["cycle_time"]
        assert result["Machine saturation"] == 0.7

    def test_calculation_result(self, pd_experiment, kam_experiment):
        # KAM's process energy use (using cycle_time) should exceed the PD figure
        # computed from the same underlying weld parameters.
        pd_result = calculate_experiment_kpis(pd_experiment, "pd")
        result = calculate_experiment_kpis(kam_experiment, "kam")

        assert result["Process energy use"] > pd_result["Process energy use"]
        assert result["Total production costs"] > result["Operating costs"]

    def test_scrap_rate_of_one_raises_zero_division(self, kam_experiment):
        # yield_rate = 1 - scrap_rate; a scrap_rate of 1 means yield_rate = 0,
        # which should surface as a ZeroDivisionError rather than silently
        # producing inf/NaN KPIs.
        kam_experiment["scrap_rate"] = 1

        with pytest.raises(ZeroDivisionError):
            calculate_experiment_kpis(kam_experiment, "kam")


@pytest.mark.django_db
def test_calculate_kpis_propagates_unrecognised_unit_error(pd_experiment):
    pd_experiment["consumables"][0]["unit"] = "something/min"

    with pytest.raises(RuntimeError, match="Cannot process unit 'something'"):
        calculate_kpis([pd_experiment], role="pd")


@pytest.mark.django_db
class TestCalculateKpis:
    def test_creates_session_and_matrix(self, pd_experiment):
        exp2 = dict(pd_experiment, experiment_id=2)
        valid_data = [pd_experiment, exp2]

        session = calculate_kpis(valid_data, role="pd")
        rows = DecisionMatrix.objects.filter(session=session)
        assert rows.count() == 2
        assert {row.name for row in rows} == {"Experiment #1", "Experiment #2"}

    def test_pd_decision_matrix(self, pd_experiment):
        session = calculate_kpis([pd_experiment], role="pd")

        names = set(Criterion.objects.filter(session=session).values_list("name", flat=True))
        assert "Tensile strength" in names

        row = DecisionMatrix.objects.get(session=session, name="Experiment #1")
        nrg = 600/3 * (5+1) / 3600
        expected = {
            'Process energy use': nrg,
            'Operating costs': 600/3/60*10*10/1000 + 600/3/3600*30*3 + nrg*0.25,
            'Process carbon footprint': 0.2,
            'Tensile strength': 450
        }
        assert row.values == expected

    def test_kam_decision_matrix(self, kam_experiment):
        exp2 = dict(kam_experiment, experiment_id=2, scrap_rate=0.2)
        session = calculate_kpis([kam_experiment, exp2], role="kam")

        names = set(Criterion.objects.filter(session=session).values_list("name", flat=True))
        assert "Machine saturation" in names

        row = DecisionMatrix.objects.get(session=session, name="Welding station #1")
        expected = {
            'Process energy use': 0.3472222222222222,
            'Operating costs': 6.688223379629629,
            'Process carbon footprint': 0.20555555555555555,
            'Tensile strength': 450,
            'Maintenance costs': 1000.0,
            'Scrap rate': 0.1,
            'Recyclability': 0.8,
            'Production cycle time': 250.0,
            'Total production costs': 30.993173439643346,
            'Product carbon footprint': 4.672839506172839,
            'Machine saturation': 0.7,
            'Process automation level': 0.5,
        }
        assert row.values == expected

        matrix = DecisionMatrix.objects.filter(session=session)
        rows = {row.name: row.values for row in matrix}
        assert rows["Welding station #1"]["Scrap rate"] == 0.1
        assert rows["Welding station #2"]["Scrap rate"] == 0.2


class RoleTests(TestCase):
    def test_api_sessions_get_their_role(self):
        from ..kpi_calc import calculate_kpis, pd_kpi_input
        data = [pd_kpi_input(create_experiment(experimentId=n).as_kpi_input()) for n in (40, 41)]
        self.assertEqual(calculate_kpis(data, role="pd").role, McdaSession.Role.PD)


class FormatNumberTests(TestCase):
    def test_three_significant_digits_without_exponent(self):
        cases = {12345.678: "12,346", 1.2345: "1.23", 0.0012345: "0.00123", 123.45: "123",
                 -0.5: "-0.500", 0.0: "0", 2.0: "2", 1234567: "1,234,567"}
        for value, text in cases.items():
            self.assertEqual(format_number(value), text, value)

    def test_missing_values_give_a_dash(self):
        import numpy as np
        for value in (None, float("nan"), np.nan):
            self.assertEqual(format_number(value), "–")

    def test_sections_have_keys_and_dashes_on_the_diagonal(self):
        import numpy as np
        prefs = pd.DataFrame([[np.nan, 0.25], [0.75, np.nan]], index=["A", "B"], columns=["A", "B"])
        sections = _build_sections({"pairwise_prefs": prefs})
        self.assertEqual(sections[0]["key"], "pairwise_prefs")
        self.assertEqual(sections[0]["data"]["rows"], [("A", ["–", "0.250"]), ("B", ["0.750", "–"])])
