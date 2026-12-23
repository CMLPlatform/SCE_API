"""The criteria catalogue (catalogue.py, scripts/make_criteria_catalogue.py)."""
from unittest.mock import MagicMock, patch

from django.test import TestCase

from ..catalogue import entries_by_key, is_computable, load_catalogue, resolve_dpp_value
from ..lca import build_supply_chain
from ..models import DecisionMatrix, McdaSession
from .helpers import create_experiment, make_user


class CatalogueTests(TestCase):
    def test_roles_filter_entries(self):
        pd_keys = {e["key"] for g in load_catalogue("pd") for e in g["entries"]}
        kam_keys = {e["key"] for g in load_catalogue("kam") for e in g["entries"]}
        self.assertIn("kpi:Operating costs", pd_keys)
        self.assertNotIn("kpi:Total production costs", pd_keys)
        self.assertIn("kpi:Total production costs", kam_keys)
        self.assertIn("lca:climate change", pd_keys)
        self.assertNotIn("lca:acidification", pd_keys)  # PD only runs GWP

    def test_pd_enters_production_cycle_time(self):
        """PD may select the cycle time, but its calculation does not provide it."""
        pd_entries = entries_by_key("pd")
        self.assertFalse(is_computable(pd_entries["kpi:Production cycle time"], "pd"))
        self.assertTrue(is_computable(pd_entries["kpi:Process energy use"], "pd"))
        self.assertTrue(is_computable(entries_by_key("kam")["kpi:Production cycle time"], "kam"))

    def test_untyped_entries_are_not_selectable(self):
        for group in load_catalogue("kam"):
            for entry in group["entries"]:
                self.assertTrue(entry["type"], entry["key"])

    def test_quality_parameters_of_alternatives_are_added(self):
        experiment = create_experiment()
        session = McdaSession.objects.create(role="pd")
        alt = DecisionMatrix.objects.create(session=session, name="a", experiment=experiment)
        groups = {g["name"]: g["entries"] for g in load_catalogue("pd", [alt])}
        self.assertEqual(groups["Technical quality"][0]["key"], "quality:strength")
        self.assertEqual(groups["Technical quality"][0]["type"], "max")

    def test_computability(self):
        self.assertTrue(is_computable({"source": "kpi", "key": "kpi:x", "type": "min"}, "pd"))
        kam_only = {"source": "kpi", "key": "kpi:x", "type": "min", "calculated_for": ["kam"]}
        self.assertFalse(is_computable(kam_only, "pd"))
        self.assertTrue(is_computable(kam_only, "kam"))
        self.assertTrue(is_computable({"source": "lca", "key": "lca:climate change", "type": "min"}, "pd"))
        self.assertFalse(is_computable({"source": "lca", "key": "lca:land use", "type": "min"}, "pd"))
        self.assertTrue(is_computable({"source": "lca", "key": "lca:land use", "type": "min"}, "kam"))
        numeric = {"source": "dpp", "key": "dpp:ProductProperties.weight", "type": "min",
                   "model": "ProductProperties"}
        self.assertFalse(is_computable(numeric, "kam"))
        binary = {"source": "dpp", "key": "dpp:ProductModel.brand", "type": "binary",
                  "model": "ProductModel"}
        self.assertTrue(is_computable(binary, "kam"))


class CatalogueScriptTests(TestCase):
    """Which dpp fields scripts/make_criteria_catalogue.py turns into criteria."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from scripts.make_criteria_catalogue import dpp_entries
        cls.entries = {e["key"]: e for group in dpp_entries().values() for e in group}

    def test_calculated_for_is_generated_and_kept(self):
        from scripts.make_criteria_catalogue import KPI_CALCULATED_FOR, merge
        self.assertEqual(KPI_CALCULATED_FOR["Production cycle time"], ["kam"])
        generated = [{"name": "Productivity", "entries": [
            {"key": "kpi:Production cycle time", "roles": ["pd", "kam"], "calculated_for": ["kam"]}]}]
        existing = [{"name": "Productivity", "entries": [
            {"key": "kpi:Production cycle time", "roles": ["pd", "kam"], "calculated_for": []}]}]
        merged = merge(generated, existing)
        self.assertEqual(merged[0]["entries"][0]["calculated_for"], [])  # manual change kept

    def test_optional_link_is_binary(self):
        entry = self.entries["dpp:ProductionLine.facility"]  # null=True
        self.assertEqual((entry["field_type"], entry["type"]), ("link", "binary"))

    def test_optional_text_label_says_available(self):
        entry = self.entries["dpp:ProductionLine.facility"]
        self.assertTrue(entry["label"].endswith(" available"))

    def test_boolean_is_min_or_max(self):
        self.assertEqual(self.entries["dpp:Process.is_outsourced"]["type"], "min")
        self.assertEqual(self.entries["dpp:Metadata.access_log_enabled"]["type"], "max")
        entry = self.entries["dpp:SecondaryProduct.is_waste"]
        self.assertEqual((entry["field_type"], entry["type"]), ("boolean", "min"))
        self.assertFalse(entry["label"].endswith(" available"))

    def test_required_fields_are_skipped(self):
        self.assertNotIn("dpp:Facility.operator", self.entries)  # required FK
        self.assertNotIn("dpp:Publisher.gtin", self.entries)  # required text

    def test_automatic_fields_are_skipped(self):
        self.assertNotIn("dpp:Metadata.creation_date", self.entries)  # auto_now_add
        self.assertNotIn("dpp:Metadata.last_modified", self.entries)  # auto_now
        self.assertNotIn("dpp:Publisher.status", self.entries)  # editable=False
        self.assertFalse([k for k in self.entries if k.endswith("_unit")])

    def test_many_to_many_is_counted(self):
        entry = self.entries["dpp:DppDetails.compliance_documents"]
        self.assertEqual((entry["field_type"], entry["type"]), ("count", "max"))
        self.assertTrue(entry["label"].startswith("Number of compliance documents"))

    def test_merge_drops_stale_dpp_entries_only(self):
        from scripts.make_criteria_catalogue import merge
        generated = [{"name": "G", "entries": [{"key": "dpp:A.x", "type": "binary", "label": "x"}]}]
        existing = [{"name": "Mine", "entries": [
            {"key": "dpp:A.x", "type": "max", "label": "X!"},
            {"key": "dpp:A.gone", "type": "binary", "label": "gone"},
            {"key": "kpi:Hand-made", "type": "min", "label": "hand"},
        ]}]
        dropped = []
        result = merge(generated, existing, dropped)
        self.assertEqual(dropped, ["dpp:A.gone"])
        entries = {e["key"]: e for e in result[0]["entries"]}
        self.assertEqual(set(entries), {"dpp:A.x", "kpi:Hand-made"})
        self.assertEqual((entries["dpp:A.x"]["type"], entries["dpp:A.x"]["label"]), ("max", "X!"))


class DppValueTests(TestCase):
    """catalogue.resolve_dpp_value on a supply chain of dss.lca.build_supply_chain."""

    def setUp(self):
        experiment = create_experiment(experimentId=30)
        data = {**experiment.as_kpi_input(), "laser_efficiency": 34,
                "welding_station_power_kw": 2, "cycle_time": 300, "scrap_rate": 0.1}
        self.line = build_supply_chain(data, make_user("dpp-user"))

    def test_link_presence(self):
        entry = {"model": "ProductionLine", "field": "facility", "type": "binary", "field_type": "link"}
        self.assertEqual(resolve_dpp_value(entry, self.line), 1.0)
        self.line.facility = None
        self.assertEqual(resolve_dpp_value(entry, self.line), 0.0)

    def test_boolean_scores_true_as_one(self):
        entry = {"source": "dpp", "key": "dpp:Process.is_outsourced", "model": "Process",
                 "field": "is_outsourced", "type": "max", "field_type": "boolean"}
        self.assertTrue(is_computable(entry, "kam"))
        self.assertEqual(resolve_dpp_value(entry, self.line), 0.0)  # welding is in-house
        no_object = {**entry, "model": "DppDetails", "field": "x"}  # chain has no DppDetails
        self.assertEqual(resolve_dpp_value(no_object, self.line), 0.0)

    def test_count_without_object_is_zero(self):
        # The generated chain has no DppDetails
        entry = {"model": "DppDetails", "field": "compliance_documents", "type": "max",
                 "field_type": "count"}
        self.assertTrue(is_computable({**entry, "source": "dpp", "key": "dpp:x"}, "kam"))
        self.assertEqual(resolve_dpp_value(entry, self.line), 0.0)

    def test_count_of_linked_objects(self):
        docs = MagicMock()
        docs.count.return_value = 3
        entry = {"model": "Fake", "field": "docs", "type": "max", "field_type": "count"}
        with patch.dict("dss.catalogue.RESOLVERS", {"Fake": lambda line: MagicMock(docs=docs)}):
            self.assertEqual(resolve_dpp_value(entry, self.line), 3.0)

    def test_presence_of_values(self):
        from django.db.models.fields.files import FieldFile
        from ..catalogue import _present
        for value in (None, False, "", [], {}, FieldFile(None, MagicMock(), "")):
            self.assertFalse(_present(value), repr(value))
        for value in (0, 0.0, True, "x", [1], {"a": 1}):
            self.assertTrue(_present(value), repr(value))


class QualityUnitTests(TestCase):
    def test_unit_of_a_kpi(self):
        from ..catalogue import kpi_unit
        self.assertEqual(kpi_unit({"name": "Strength", "unit": "N"}), "N")       # Its own
        self.assertEqual(kpi_unit({"name": "Gap width (mm)"}), "mm")              # Suffix
        self.assertEqual(kpi_unit({"name": "Hardness [HRC]"}), "HRC")
        self.assertEqual(kpi_unit({"name": "Tensile strength"}), "MPa")          # Known name
        self.assertEqual(kpi_unit({"name": "porosity"}), "%")
        self.assertEqual(kpi_unit({"name": "Colour"}), "")

    def test_quality_entries_get_the_unit(self):
        experiment = create_experiment()
        experiment.quality_parameters = [{"name": "Weld depth", "value": 2, "target": "max"}]
        experiment.save()
        session = McdaSession.objects.create(role="pd")
        alt = DecisionMatrix.objects.create(session=session, name="a", experiment=experiment)
        self.assertEqual(entries_by_key("pd", [alt])["quality:Weld depth"]["unit"], "mm")
