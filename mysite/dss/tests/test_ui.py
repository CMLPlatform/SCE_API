"""The UI-driven DSS workflow (ui_views.py, tasks.py) and its presentation."""
from unittest.mock import patch

from django.test import override_settings, TestCase
from django.urls import reverse

from dpp.models import Company, ProductionLine, Publisher

from ..catalogue import load_catalogue, missing_cells
from ..lca import build_supply_chain, delete_supply_chain
from ..models import Criterion, CritGroup, DppDefaults, McdaSession, ResultPlot, WeldingSetup, WeldStation
from .helpers import SYNC, create_experiment, create_station, make_user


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

    def test_pd_enters_production_cycle_time(self):
        """The PD calculation has no cycle time: PD selects it as an entered criterion."""
        session = self.start()
        url = reverse("dss_ui:criteria", kwargs={"token": session.token})
        entry = next(e for g in self.client.get(url).context["groups"] for e in g["entries"]
                     if e["key"] == "kpi:Production cycle time")
        self.assertFalse(entry["computable"])  # shown with the "enter" badge

        response = self.client.post(url, {"criteria": ["kpi:Process energy use", "kpi:Production cycle time"]})
        self.assertRedirects(response, reverse("dss_ui:values", kwargs={"token": session.token}))
        cycle_time = session.all_criteria.get(key="kpi:Production cycle time")
        self.assertEqual((cycle_time.source, cycle_time.mandatory), ("manual", True))
        self.assertEqual(session.all_criteria.get(key="kpi:Process energy use").source, "kpi")

        cells = missing_cells(session)
        self.assertEqual({c for c, _ in cells}, {cycle_time})
        data = {f"value_{c.pk}_{a.pk}": value for (c, a), value in zip(cells, ["240", "300"])}
        self.client.post(reverse("dss_ui:values", kwargs={"token": session.token}), data)
        session.refresh_from_db()
        self.assertEqual(session.status, "calculated", session.error_message)
        entered = sorted(alt.values[cycle_time.name] for alt in session.alternatives.all())
        self.assertEqual(entered, [240, 300])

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


class PresentationTests(TestCase):
    def test_header_breaks_before_on(self):
        from ..templatetags.dss_tags import break_before_on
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


class ThresholdPageTests(TestCase):
    """Step 5.2 with PROMETHEE and a veto: thresholds are entered as percentages."""

    def setUp(self):
        user = make_user()
        self.client.force_login(user)
        self.session = McdaSession.objects.create(
            user=user, role="pd", status="calculated", scenario="random",
            method="promethee", weight_mode="flat", veto_type="hard")
        group = CritGroup.objects.create(session=self.session, name="Economic")
        Criterion.objects.create(session=self.session, name="cost", group=group, direction="min")
        self.url = reverse("dss_ui:preferences", kwargs={"token": self.session.token, "part": 2})

    def test_inputs_show_percent(self):
        response = self.client.get(self.url)
        self.assertContains(response, 'placeholder="e.g. 20-80"')
        self.assertContains(response, '<span class="input-group-text">%</span>', count=2)

    def test_invalid_percentages_are_shown(self):
        response = self.client.post(self.url, {"threshold_cost": "20-5", "veto_cost": "1500"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "The first percentage must be")
        self.assertContains(response, "Percentages must be between 0 and 1000.")

    def test_valid_percentages_are_saved(self):
        self.client.post(self.url, {"threshold_cost": "5-20", "veto_cost": "40"})
        self.session.refresh_from_db()
        self.assertEqual(self.session.thresholds, {"cost": [5, 20]})
        self.assertEqual(self.session.veto_thresholds, {"cost": 40})
