"""Tests of the UI-driven DSS workflow (ui_views.py, tasks.py, catalogue.py)
and of the helpers it added to dss.lca."""
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from dpp.models import BackgroundProcess, Company, ProductExchange, ProductionLine, Publisher

from .catalogue import is_computable, load_catalogue, missing_cells, resolve_dpp_value
from .forms import WeightsThresholdsForm
from .lca import build_supply_chain, delete_supply_chain, welding_process_gwp
from .models import (
    CritGroup, Criterion, DecisionMatrix, DppDefaults, McdaSession, ResultPlot, Results,
    WeldingSetup, WeldStation,
)
from .tests import create_experiment, create_station

SYNC = override_settings(DSS_SYNC_CALCULATION=True, DSS_RUN_LCA=False)


def make_user(name="pd-user") -> User:
    return User.objects.create_user(username=name, password="secret-pass-123")


class CatalogueTests(TestCase):
    def test_roles_filter_entries(self):
        pd_keys = {e["key"] for g in load_catalogue("pd") for e in g["entries"]}
        kam_keys = {e["key"] for g in load_catalogue("kam") for e in g["entries"]}
        self.assertIn("kpi:Operating costs", pd_keys)
        self.assertNotIn("kpi:Total production costs", pd_keys)
        self.assertIn("kpi:Total production costs", kam_keys)
        self.assertIn("lca:climate change", pd_keys)
        self.assertNotIn("lca:acidification", pd_keys)  # PD only runs GWP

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
        from .catalogue import _present
        for value in (None, False, "", [], {}, FieldFile(None, MagicMock(), "")):
            self.assertFalse(_present(value), repr(value))
        for value in (0, 0.0, True, "x", [1], {"a": 1}):
            self.assertTrue(_present(value), repr(value))


@SYNC
class PdFlowTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.client.force_login(self.user)
        self.e1 = create_experiment(experimentId=1)
        self.e2 = create_experiment(experimentId=2, weldSpeed=4)
        self.e3 = create_experiment(experimentId=3, weldLength=800)

    def test_login_required(self):
        self.client.logout()
        response = self.client.get(reverse("dss_ui:welcome"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response.url)

    def test_welcome_starts_either_role(self):
        response = self.client.get(reverse("dss_ui:welcome"))
        self.assertContains(response, reverse("dss_ui:pd_select"))
        self.assertContains(response, reverse("dss_ui:stations"))

    def test_pages_without_session_have_their_role(self):
        response = self.client.get(reverse("dss_ui:pd_select"))
        self.assertEqual(response.context["role"], "pd")
        response = self.client.get(reverse("dss_ui:stations"))
        self.assertEqual(response.context["role"], "kam")
        self.assertEqual(response.context["ui_steps"][0]["key"], "stations")

    def test_experiments_grouped_and_warning(self):
        response = self.client.get(reverse("dss_ui:pd_select"))
        self.assertEqual(len(response.context["groups"]), 2)
        response = self.client.post(reverse("dss_ui:pd_select"),
                                    {"experiments": [1, 3]}, follow=True)
        self.assertContains(response, "may not be comparable")

    def test_at_least_two_experiments(self):
        response = self.client.post(reverse("dss_ui:pd_select"), {"experiments": [1]})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(McdaSession.objects.exists())

    def start(self) -> McdaSession:
        self.client.post(reverse("dss_ui:pd_select"), {"experiments": [1, 2]})
        session = McdaSession.objects.get()
        self.assertEqual((session.user, session.role), (self.user, "pd"))
        return session

    def test_full_flow(self):
        session = self.start()
        url = reverse("dss_ui:criteria", kwargs={"token": session.token})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        keys = ["kpi:Process energy use", "kpi:Operating costs", "quality:strength",
                "dpp:ProductProperties.weight"]
        response = self.client.post(url, {"criteria": keys})
        self.assertEqual(self.client.get(reverse("dss_ui:welcome")).status_code, 200)
        # The product weight cannot be calculated: enter it
        self.assertRedirects(response, reverse("dss_ui:values", kwargs={"token": session.token}))
        weight = session.all_criteria.get(key="dpp:ProductProperties.weight")
        self.assertEqual((weight.source, weight.mandatory, weight.direction), ("manual", True, "min"))

        cells = missing_cells(session)
        self.assertEqual(len(cells), 2)
        data = {f"value_{c.pk}_{a.pk}": value for (c, a), value in zip(cells, ["4", "3.5, 4.5"])}
        response = self.client.post(reverse("dss_ui:values", kwargs={"token": session.token}), data)
        self.assertRedirects(response, reverse("dss_ui:calculate", kwargs={"token": session.token}),
                             target_status_code=302)
        session.refresh_from_db()
        self.assertEqual(session.status, "calculated", session.error_message)
        values = session.alternatives.get(experiment=self.e2).values
        self.assertEqual(values["Product weight (product properties)"] if "Product weight (product properties)" in values
                         else values[weight.name], [3.5, 4.5])
        self.assertEqual(values["strength"], 10)

        response = self.client.get(reverse("dss_ui:matrix", kwargs={"token": session.token}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["rows"]), 4)

        # MCDA preferences (step 5.1-5.3) and results
        part = lambda n: reverse("dss_ui:preferences", kwargs={"token": session.token, "part": n})
        response = self.client.get(part(1))
        self.assertContains(response, "Step 5.1")
        response = self.client.post(part(1), {"scenario": "deterministic", "method": "simple",
                                                "weight_mode": "flat", "veto_type": "no"})
        self.assertRedirects(response, part(2))
        response = self.client.get(part(2))
        self.assertContains(response, "importance-section")
        self.assertContains(response, "imp-block")
        weights = {f"local_weight_{c.name}": "0.25" for c in session.criteria}
        response = self.client.post(part(2), weights)
        # A value is a range: sampling settings are needed
        self.assertRedirects(response, part(3))
        response = self.client.post(part(3), {"n_samples": 200})
        self.assertRedirects(response, reverse("results", kwargs={"token": session.token}))
        session.refresh_from_db()
        self.assertEqual(session.status, "complete")

        response = self.client.get(reverse("results", kwargs={"token": session.token}))
        self.assertContains(response, "Recommend for KAM")
        # Plots are stored in the database, so any worker process can serve them
        plot = ResultPlot.objects.filter(results__session=session).first()
        self.assertIsNotNone(plot)
        response = self.client.get(reverse("mcda-plot", kwargs={"token": session.token, "plot_name": plot.name}))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.lstrip().startswith(b"<?xml") or b"<svg" in response.content[:500])
        alt = session.alternatives.get(experiment=self.e1)
        self.client.post(reverse("dss_ui:recommend", kwargs={"token": session.token, "pk": alt.pk}),
                         {"recommended": "1"})
        self.e1.refresh_from_db()
        self.assertTrue(self.e1.recommended)

    def test_other_users_cannot_open_a_session(self):
        session = self.start()
        self.client.force_login(make_user("someone-else"))
        response = self.client.get(reverse("dss_ui:criteria", kwargs={"token": session.token}))
        self.assertEqual(response.status_code, 404)
        response = self.client.get(reverse("dss_ui:preferences", kwargs={"token": session.token, "part": 1}))
        self.assertEqual(response.status_code, 404)

    def test_preferences_wait_for_calculation(self):
        session = self.start()
        response = self.client.get(reverse("dss_ui:preferences", kwargs={"token": session.token, "part": 1}))
        self.assertRedirects(response, reverse("dss_ui:calculate", kwargs={"token": session.token}))

    @override_settings(DSS_RUN_LCA=True)
    def test_lca_replaces_carbon_footprint(self):
        session = self.start()
        self.client.post(reverse("dss_ui:criteria", kwargs={"token": session.token}),
                         {"criteria": ["kpi:Process carbon footprint", "lca:climate change"]})
        with patch("dss.lca.supply_chain_lca", return_value={"climate change": 7.5}) as lca, \
             patch("dss.lca.welding_process_gwp", return_value=1.25):
            self.client.post(reverse("dss_ui:calculate", kwargs={"token": session.token}))
        session.refresh_from_db()
        self.assertEqual(session.status, "calculated", session.error_message)
        self.assertEqual(lca.call_args.args[1], ["climate change"])  # PD: GWP only
        alt = session.alternatives.first()
        self.assertEqual(alt.values["Process carbon footprint"], 1.25)
        self.assertEqual(alt.values["Climate change"], 7.5)
        self.assertIsNotNone(alt.production_line)

    @override_settings(DSS_RUN_LCA=True)
    def test_failed_lca_keeps_kpi_estimate_with_warning(self):
        session = self.start()
        self.client.post(reverse("dss_ui:criteria", kwargs={"token": session.token}),
                         {"criteria": ["kpi:Process carbon footprint", "kpi:Operating costs"]})
        with patch("dss.lca.supply_chain_lca", side_effect=RuntimeError("no database")):
            self.client.post(reverse("dss_ui:calculate", kwargs={"token": session.token}))
        session.refresh_from_db()
        self.assertEqual(session.status, "calculated")
        self.assertEqual(len(session.progress["warnings"]), 2)

    def test_deleting_a_session_removes_its_supply_chains(self):
        session = self.start()
        alt = session.alternatives.first()
        line = build_supply_chain(
            {**alt.experiment.as_kpi_input(), "laser_efficiency": 34, "welding_station_power_kw": 2},
            self.user, name_prefix="DSS test: ")
        alt.production_line = line
        alt.save()
        session.delete()
        self.assertFalse(ProductionLine.objects.filter(pk=line.pk).exists())


@SYNC
class KamFlowTests(TestCase):
    def setUp(self):
        self.user = make_user("kam-user")
        self.client.force_login(self.user)
        self.experiment = create_experiment(experimentId=10)
        self.s1 = create_station(name="Line A")
        self.s2 = create_station(name="Line B", maxPowerkW=12)

    def formset_data(self, rows):
        data = {"form-TOTAL_FORMS": len(rows), "form-INITIAL_FORMS": 0,
                "form-MIN_NUM_FORMS": 0, "form-MAX_NUM_FORMS": 1000}
        for i, row in enumerate(rows):
            for key, value in row.items():
                data[f"form-{i}-{key}"] = value
        return data

    def setup_row(self, station, **extra):
        return {"experiment": self.experiment.pk, "station": station.pk, "cycle_time": 250,
                "scrap_rate": 0.1, "recyclability": "high", **extra}

    def test_pages_render(self):
        for name in ("welcome", "stations", "kam_setups"):
            self.assertEqual(self.client.get(reverse(f"dss_ui:{name}")).status_code, 200, name)
        self.assertContains(self.client.get(reverse("dss_ui:stations") + f"?edit={self.s1.pk}"),
                            "Save")

    def test_station_duplicate_and_location(self):
        response = self.client.post(reverse("dss_ui:station_duplicate", kwargs={"pk": self.s1.pk}))
        copy = WeldStation.objects.get(name="Line A-copy")
        self.assertIn(f"edit={copy.pk}", response.url)
        fields = {"name": "Line A Poland", "country": "PL", "max_power_kw": copy.max_power_kw,
                  "welding_station_power_kw": copy.welding_station_power_kw,
                  "n_operators": copy.n_operators, "maintenance_costs": copy.maintenance_costs,
                  "capex": ""}
        self.client.post(reverse("dss_ui:station_edit", kwargs={"pk": copy.pk}),
                         {f"st{copy.pk}-{name}": value for name, value in fields.items()})
        copy.refresh_from_db()
        self.assertEqual((copy.name, str(copy.country)), ("Line A Poland", "PL"))
        self.assertEqual(copy.max_power_kw, self.s1.max_power_kw)

    def test_station_location_overrules_experiment_country(self):
        self.s1.country = "PL"
        self.s1.save()
        setup = WeldingSetup(experiment=self.experiment, station=self.s1, cycle_time=1, scrap_rate=0)
        self.assertEqual(str(setup.as_kpi_input()["country"]), "PL")

    def test_setups_need_two_columns_and_enough_power(self):
        response = self.client.post(reverse("dss_ui:kam_setups"),
                                    self.formset_data([self.setup_row(self.s1)]))
        self.assertContains(response, "at least two welding setups")
        weak = create_station(name="Weak", maxPowerkW=1)
        response = self.client.post(reverse("dss_ui:kam_setups"), self.formset_data(
            [self.setup_row(self.s1), self.setup_row(weak)]))
        self.assertContains(response, "must be above")
        self.assertFalse(McdaSession.objects.exists())

    def test_full_flow_to_dpp(self):
        rows = [self.setup_row(self.s1, preprocesses=["pickling"], prod_0="low"),
                self.setup_row(self.s2)]
        response = self.client.get(reverse("dss_ui:kam_setups"))
        self.assertEqual(response.status_code, 200)
        response = self.client.post(reverse("dss_ui:kam_setups"), self.formset_data(rows))
        session = McdaSession.objects.get()
        self.assertRedirects(response, reverse("dss_ui:criteria", kwargs={"token": session.token}))
        setup = WeldingSetup.objects.get(station=self.s1)
        self.assertEqual(setup.preprocesses, [{"name": "pickling", "time": [10, 30]}])
        self.assertEqual(setup.productivity[0]["value"], "low")

        # Default criteria, all calculated: straight to the calculation
        self.client.get(reverse("dss_ui:criteria", kwargs={"token": session.token}))
        keys = ["kpi:Total production costs", "kpi:Scrap rate", "kpi:Recyclability",
                "productivity:efficiency", "dpp:ProductModel.brand",
                "dpp:Process.functional_flow", "dpp:DppDetails.compliance_documents"]
        response = self.client.post(reverse("dss_ui:criteria", kwargs={"token": session.token}),
                                    {"criteria": keys})
        self.assertRedirects(response, reverse("dss_ui:calculate", kwargs={"token": session.token}))
        self.client.post(reverse("dss_ui:calculate", kwargs={"token": session.token}))
        session.refresh_from_db()
        self.assertEqual(session.status, "calculated", session.error_message)
        alt = session.alternatives.get(setup=setup)
        self.assertEqual(alt.values["efficiency"], 0)  # "low" overrides the station's "high"
        self.assertEqual(alt.values["Brand available"], 0.0)  # Binary: absent
        self.assertEqual(alt.values["Main output available"], 1.0)  # Link: present
        self.assertEqual(alt.values["Number of compliance documents"], 0.0)
        line = alt.production_line
        self.assertTrue(line.name.startswith("DSS "))

        # Recalculating replaces the supply chains
        self.client.post(reverse("dss_ui:calculate", kwargs={"token": session.token}))
        self.assertFalse(ProductionLine.objects.filter(pk=line.pk).exists())
        alt.refresh_from_db()
        line = alt.production_line

        # KAM 7: DPP data, prefilled from the user's defaults
        operator = Company.objects.get(name="Example Manufacturer GmbH", pk=self.s1.operator_id)
        DppDefaults.objects.create(user=self.user, gtin="1234567890123", credential_format="json_ld")
        url = reverse("dss_ui:dpp", kwargs={"token": session.token, "pk": alt.pk})
        response = self.client.get(url)
        self.assertEqual(response.context["publisher_form"].initial["gtin"], "1234567890123")
        data = {
            "pub-amount": 3, "pub-gtin": "1234567890123", "pub-issuer": operator.pk,
            "pub-reo": operator.pk, "pub-version": "1.0", "pub-language": "EN",
            "pub-verification_type": 0, "pub-credential_format": "xml",
            "pub-storage_location": 0, "pub-audit_trail_mechanism": 0,
            "pub-update_interval": "-", "pub-access_log_enabled": "on",
            "pub-save_as_defaults": "on",
            "prop-weight": 4, "prop-weight_unit": "kg", "prop-volume": 0.001,
            "prop-volume_unit": "m3", "prop-density": 4000,
            "det-warranty_period": 2, "det-spare_parts_availability_duration": 5,
            "det-takeback_system": "no",
        }
        response = self.client.post(url, data)
        publisher = Publisher.objects.get(production_line=line)
        self.assertRedirects(response, reverse("dpp:publisher_detail", kwargs={"pk": publisher.pk}))
        self.assertEqual(publisher.amount, 3)
        self.assertEqual(DppDefaults.objects.get(user=self.user).credential_format, "xml")
        self.assertTrue(hasattr(line.final_product, "properties"))
        # Lines with a publisher are kept when calculating again
        self.assertFalse(delete_supply_chain(line))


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


class StationCreateTests(TestCase):
    def setUp(self):
        self.url = reverse("dss_ui:station_create")
        create_station(name="Template")  # Known productivity KPI: efficiency (target max)
        self.data = {
            "name": "Line C", "country": "FR", "max_power_kw": 8, "welding_station_power_kw": 10,
            "laser_efficiency": 30, "n_operators": 2, "maintenance_costs": 5000, "prod_0": "Medium",
        }

    def test_login_required(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])

    def test_create_with_productivity(self):
        self.client.force_login(make_user("kam-user"))
        self.assertContains(self.client.get(self.url), "efficiency")
        response = self.client.post(self.url, self.data)
        station = WeldStation.objects.get(name="Line C")
        self.assertRedirects(response, f"{reverse('dss_ui:stations')}#station-{station.pk}",
                             fetch_redirect_response=False)
        self.assertEqual(str(station.country), "FR")
        self.assertEqual(station.productivity, [{"name": "efficiency", "value": "medium", "target": "max"}])

    def test_next_is_followed_only_within_the_site(self):
        self.client.force_login(make_user("kam-user"))
        back = reverse("dss_ui:kam_setups")
        response = self.client.post(f"{self.url}?next={back}", self.data)
        self.assertRedirects(response, back, fetch_redirect_response=False)
        response = self.client.post(f"{self.url}?next=https://evil.example/", {**self.data, "name": "Line D"})
        self.assertTrue(response["Location"].startswith(reverse("dss_ui:stations")))

    def test_invalid_productivity_is_rejected(self):
        self.client.force_login(make_user("kam-user"))
        response = self.client.post(self.url, {**self.data, "prod_0": "excellent"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("prod_0", response.context["form"].errors)
        self.assertFalse(WeldStation.objects.filter(name="Line C").exists())


class RoleTests(TestCase):
    def test_api_sessions_get_their_role(self):
        from .kpi_calc import calculate_kpis, pd_kpi_input
        data = [pd_kpi_input(create_experiment(experimentId=n).as_kpi_input()) for n in (40, 41)]
        self.assertEqual(calculate_kpis(data, role="pd").role, McdaSession.Role.PD)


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
        from .serializers import WeldingSetupSerializer
        from .tests import setup_payload
        serializer = WeldingSetupSerializer(data=setup_payload(self.experiment, self.station, cycleTime=150))
        self.assertFalse(serializer.is_valid())
        self.assertIn("cycleTime", serializer.errors)


class MissingValueFieldTests(TestCase):
    def test_productivity_takes_qualitative_values(self):
        from django import forms as django_forms
        from .forms import QualitativeValueField
        field = QualitativeValueField()
        self.assertEqual(field.clean("Medium"), 0.5)
        self.assertEqual(field.clean("high"), 1.0)
        self.assertEqual(field.clean("0.3"), 0.3)
        self.assertEqual(field.clean("0.2, 0.8"), [0.2, 0.8])
        with self.assertRaises(django_forms.ValidationError):
            field.clean("great")

    def test_missing_productivity_cell_uses_the_qualitative_field(self):
        from .forms import MissingValuesForm, QualitativeValueField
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


class PresentationTests(TestCase):
    def test_header_breaks_before_on(self):
        from .templatetags.dss_tags import break_before_on
        self.assertEqual(break_before_on("Setup 1: <b> on Line A"), "Setup 1: &lt;b&gt;<br>on Line A")

    def test_kpi_groups_first_dpp_groups_last(self):
        sources = [group["entries"][0]["source"] for group in load_catalogue("kam")]
        self.assertEqual(sources[0], "kpi")
        self.assertEqual(sources[-1], "dpp")
        self.assertEqual(sources, sorted(sources, key=["kpi", "lca", "dpp"].index))

    def test_dpp_labels_keep_capitals_and_have_no_model(self):
        from scripts.make_criteria_catalogue import dpp_entries
        entries = {e["key"]: e for group in dpp_entries().values() for e in group}
        self.assertEqual(entries["dpp:ProductModel.taric_code"]["label"], "TARIC code available")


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
