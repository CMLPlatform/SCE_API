"""The background database of the LCAs (setting LCA_BACKGROUND), the biosphere
guard, waste-treatment signs, and the DSS background links (pre-/post-processes,
composite materials). Brightway is mocked: no database is needed."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

from dpp import lca as dpp_lca

from .. import lca as dss_lca
from ..models import base_material

ECO_BIO, EF_BIO = "ecoinvent-3.12-biosphere", "ef-3.1-biosphere"
DATABASES = {
    "ecoinvent-3.12-cutoff": {"depends": [ECO_BIO]},
    "bafu-2026": {"depends": ["bafu-2026-residual", EF_BIO]},
    "bafu-2026-residual": {"depends": []},
    "Pre_and_Post_processes": {"depends": ["ecoinvent-3.12-cutoff"]},
    ECO_BIO: {"depends": []},
    EF_BIO: {"depends": []},
}
ECO_GWP = ("ecoinvent-3.12", "EF v3.1", "climate change", "GWP100")
SENTIER_GWP = ("sentier", "EF v3.1", "Climate change")
METHOD_BIOSPHERE = {ECO_GWP: ECO_BIO, SENTIER_GWP: EF_BIO}


def fake_bwd(databases=DATABASES):
    return SimpleNamespace(databases=databases, methods=[ECO_GWP, SENTIER_GWP])


class BackgroundSettingTests(SimpleTestCase):
    def setUp(self):
        patcher = patch.object(dpp_lca, "_method_biosphere", side_effect=METHOD_BIOSPHERE.get)
        patcher.start()
        self.addCleanup(patcher.stop)

    @override_settings(LCA_BACKGROUND="ecoinvent")
    def test_ecoinvent_uses_ecoinvent_methods(self):
        with patch.object(dpp_lca, "bwd", fake_bwd()):
            self.assertEqual(dpp_lca.background_database(), "ecoinvent-3.12-cutoff")
            self.assertEqual(dpp_lca.select_methods("EF v3.1"), [ECO_GWP])

    @override_settings(LCA_BACKGROUND="bafu")
    def test_bafu_uses_sentier_methods(self):
        with patch.object(dpp_lca, "bwd", fake_bwd()):
            self.assertEqual(dpp_lca.background_database(), "bafu-2026")
            self.assertEqual(dpp_lca.select_methods("EF v3.1"), [SENTIER_GWP])

    @override_settings(LCA_BACKGROUND="ecoinvent")
    def test_falls_back_to_the_installed_database(self):
        only_bafu = {k: v for k, v in DATABASES.items() if not k.startswith(("ecoinvent", "Pre"))}
        with patch.object(dpp_lca, "bwd", fake_bwd(only_bafu)), self.assertLogs("dpp.lca", "WARNING"):
            self.assertEqual(dpp_lca.background_database(), "bafu-2026")

    @override_settings(LCA_BACKGROUND="other")
    def test_unknown_setting(self):
        with patch.object(dpp_lca, "bwd", fake_bwd()), self.assertRaises(ValueError):
            dpp_lca.background_database()

    @override_settings(LCA_BACKGROUND="ecoinvent")
    def test_guard_rejects_a_chain_with_another_biosphere(self):
        databases = {**DATABASES, "dpp_x": {"depends": ["ecoinvent-3.12-cutoff", "bafu-2026", ECO_BIO]}}
        with patch.object(dpp_lca, "bwd", fake_bwd(databases)):
            with self.assertRaises(dpp_lca.DppDataError) as caught:
                dpp_lca.check_biosphere(["dpp_x"], ECO_GWP)
            self.assertIn("bafu-2026", str(caught.exception))
            # Indirect dependencies count; a consistent chain passes
            databases["dpp_y"] = {"depends": ["Pre_and_Post_processes", ECO_BIO]}
            dpp_lca.check_biosphere(["dpp_y"], ECO_GWP)

    def test_waste_treatment_sign_follows_the_reference_product(self):
        dpp_lca.reference_sign.cache_clear()
        activities = {
            ("eco", "msw"): MagicMock(**{"production.return_value": [{"amount": -1.0}]}),
            ("bafu", "msw"): MagicMock(**{"production.return_value": [{"amount": 1.0}]}),
        }
        with patch.object(dpp_lca.bwd, "get_activity", side_effect=activities.get):
            self.assertEqual(dpp_lca.reference_sign(("eco", "msw")), -1)
            self.assertEqual(dpp_lca.reference_sign(("bafu", "msw")), 1)
        dpp_lca.reference_sign.cache_clear()


class BackgroundLinkTests(SimpleTestCase):
    def test_base_material(self):
        self.assertEqual(base_material([{"name": "Steel sheets"}]), "steel")
        self.assertEqual(base_material([{"name": "Aluminium sheet"}, {"name": "Aluminium filler wire"}]), "aluminium")
        self.assertIsNone(base_material([{"name": "Steel sheets"}, {"name": "Aluminium sheet"}]))
        self.assertIsNone(base_material([{"name": "Copper"}]))

    def test_spec_with_its_own_database_and_input_name(self):
        links = dss_lca.load_background_links()["ecoinvent-3.12-cutoff"]
        spec = dss_lca._link_spec("pickling for steel", links)
        self.assertEqual(spec["database"], "Pre_and_Post_processes")
        activity = {"name": "pickling for steel", "location": "NL"}
        with patch.object(dss_lca.bwd, "databases", DATABASES), \
             patch.object(dss_lca, "_activities_named", return_value=[activity]) as named:
            found = dss_lca._find_activity("ecoinvent-3.12-cutoff", spec, "NL", "pickling for steel")
        self.assertIs(found, activity)
        named.assert_called_once_with("Pre_and_Post_processes", "pickling for steel")

    def test_composite_activity_combines_material_and_processing(self):
        material = {"name": "market for steel, low-alloyed", "unit": "kilogram", "key": ("eco", "steel")}
        rolling = {"name": "market for sheet rolling, steel", "unit": "kilogram", "key": ("eco", "rolling")}
        class Act(dict):
            key = None
        acts = {}
        for p in (material, rolling):
            act = Act(p)
            act.key = p["key"]
            acts[p["name"]] = act
        database = MagicMock()
        database.get.side_effect = KeyError("not there")
        composite = MagicMock()
        database.new_activity.return_value = composite
        spec = dss_lca.load_background_links()["ecoinvent-3.12-cutoff"]["Steel sheets"]
        with patch.object(dss_lca, "_find_activity", side_effect=lambda db, part, country, name: acts[part["name"]]), \
             patch.object(dss_lca.bwd, "Database", return_value=database), \
             patch.object(dss_lca.bwd, "databases", {"dss-composites-ecoinvent-3.12-cutoff": {}}):
            result = dss_lca._composite_activity("ecoinvent-3.12-cutoff", "Steel sheets", spec, "NL")
        self.assertIs(result, composite)
        kwargs = database.new_activity.call_args.kwargs
        self.assertEqual((kwargs["name"], kwargs["unit"]), ("Steel sheets", "kilogram"))
        inputs = [c.kwargs for c in composite.new_exchange.call_args_list]
        self.assertEqual([(i["type"], i["amount"]) for i in inputs],
                         [("production", 1), ("technosphere", 1.0), ("technosphere", 1.0)])
        self.assertEqual([i["input"]["name"] for i in inputs[1:]], [material["name"], rolling["name"]])
        database.process.assert_called_once()
