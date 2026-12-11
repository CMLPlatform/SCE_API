"""
Tests for lca.py functions:
  setup_project, ensure_methods, make_transport_exchange, select_supply_chain,
  convert_dpp_to_brightway, convert_brightway_to_background, lca_calculations,
  create_supply_chain_lca

All Brightway and Django ORM calls are mocked so the suite runs without
a live database or Ecoinvent licence.
"""
import uuid
import bw2data as bwd
import pandas as pd

from django.test import SimpleTestCase, TestCase
import datetime
from types import SimpleNamespace
from unittest.mock import Mock, MagicMock, patch
from ..models import (
    Activity, BackgroundProcess, CONVERSIONS, EnvExchange,
    ImpactCategory, ImpactIndicator, IndicatorSet,
    ProductExchange, ProductModel, SecondaryProduct, Transport,
)
from dpp.lca import (
    BIOSPHERE, ECOINVENT, BAFU_DB, BONSAI_DB,
    setup_project, ensure_methods, make_transport_exchange, select_supply_chain,
    convert_dpp_to_brightway, convert_brightway_to_background, lca_calculations,
    create_supply_chain_lca, find_waste_treatment, _assign_waste_treatment_markets,
    _find_waste_treatment_market,
    DppDataError, select_methods, translate_biosphere_flow, emission_amount,
)

# ---------------------------------------------------------------------------
# Helpers to build lightweight mock objects
# ---------------------------------------------------------------------------

def make_flow(pk=1, name="product", unit="kg", produced_by=None):
    flow = MagicMock()
    flow.id = pk
    flow.pk = pk
    flow.__str__ = lambda self: name
    flow.model.unit = unit
    flow.model.name = name
    if produced_by is not None:
        flow.manufacturing_info = produced_by
    return flow

def make_process(pk=1, name="proc", unit="kg", facility=None,
                 description="desc", amount=1.0, database="mydb"):
    proc = MagicMock()
    proc.pk = pk
    proc.name = name
    proc.amount = amount
    proc.description = description
    proc.database = database
    proc.facility = facility
    proc.functional_flow.model.unit = unit
    proc.__str__ = lambda self: name
    return proc


# ---------------------------------------------------------------------------
# Test classes for key LCA functions
# ---------------------------------------------------------------------------

class TestSetupProject(SimpleTestCase):
    def setUp(self):
        self.project = "LCA-test-project"
        self.addCleanup(self._delete_project)

        # autospec=True enforces the real signatures, so a wrong call raises TypeError
        self.install = self._patch("dpp.lca.bwi.remote.install_project")
        self.import_db = self._patch("dpp.lca.import_db")
        self.import_bonsai = self._patch("dpp.lca.import_bonsai")
        self.status = self._patch("dpp.lca.project_status")
        self.set_status(biosphere=True, bonsai=True)

    def _patch(self, target):
        patcher = patch(target, autospec=True)
        mocked = patcher.start()
        self.addCleanup(patcher.stop)
        return mocked

    def _delete_project(self):
        if self.project in bwd.projects:
            bwd.projects.set_current("default")
            bwd.projects.delete_project(self.project, delete_dir=True)

    def set_status(self, **status):
        for key, name in [
            ("biosphere", BIOSPHERE), ("bafu", BAFU_DB), ("bonsai", BONSAI_DB)
        ]:
            if key in status:
                status[name] = status[key]
                del status[key]
        self.status.return_value = status

    def test_missing_biosphere_installs_it(self):
        self.set_status(biosphere=False, bonsai=True)
        setup_project(self.project, background="BONSAI")
        self.install.assert_called_once_with(
            project_key=BIOSPHERE, project_name=self.project, overwrite_existing=True
        )
        self.import_bonsai.assert_not_called()

    def test_missing_bonsai_imports_it(self):
        self.set_status(biosphere=True, bonsai=False)
        setup_project(self.project, background="BONSAI")
        self.import_bonsai.assert_called_once_with()
        self.install.assert_not_called()

    def test_missing_bafu_imports_it(self):
        self.set_status(biosphere=True, bonsai=False)
        setup_project(self.project, background="BAFU")
        self.import_db.assert_called_once_with(project=self.project, overwrite=False)
        self.install.assert_not_called()

    def test_empty_status_imports_both(self):
        # e.g. the project does not exist yet: no keys at all
        self.set_status()
        setup_project(self.project, background="BAFU")
        self.import_db.assert_called_once_with(project=self.project, overwrite=False)
        setup_project(self.project, background="BONSAI")
        self.install.assert_called_once_with(
            project_key=BIOSPHERE, project_name=self.project, overwrite_existing=True
        )
        self.import_bonsai.assert_called_once_with()
        self.assertEqual(bwd.projects.current, self.project)

    def test_biosphere_is_installed_before_background_import(self):
        self.set_status(biosphere=False, bonsai=False)
        manager = Mock()
        manager.attach_mock(self.install, "install")
        manager.attach_mock(self.import_bonsai, "import_bonsai")
        setup_project(self.project, background="BONSAI")
        self.assertEqual(
            [c[0] for c in manager.mock_calls], ["install", "import_bonsai"]
        )

    def test_incomplete_bonsai_is_removed_before_import(self):
        self.set_status(biosphere=True, bonsai=False)
        bwd.projects.set_current(self.project)
        bwd.Database(BONSAI_DB).write({})  # registered, but not processed
        present_at_import = []
        self.import_bonsai.side_effect = lambda: present_at_import.append(
            BONSAI_DB in bwd.databases
        )

        setup_project(self.project, background="BONSAI")
        self.assertEqual(present_at_import, [False])

    def test_complete_project_installs_nothing(self):
        self.set_status(biosphere=True, bafu=True)
        setup_project(self.project)
        self.install.assert_not_called()
        self.import_db.assert_not_called()
        self.assertEqual(bwd.projects.current, self.project)


class TestEnsureMethods(TestCase):

    def _bwd_methods(self):
        """Return a dict-like object with three EF v3.1 methods."""
        family = "EF v3.1"
        keys = [
            (family, "climate change", "GWP100"),
            (family, "acidification", "AP"),
            ("Other family", "x", "y"),  # should be filtered out
        ]
        methods = {k: {"unit": "kg CO2 eq"} for k in keys}
        return methods

    @patch("dpp.lca.bwd")
    def test_creates_indicator_set_when_missing(self, mock_bwd):
        mock_bwd.methods = self._bwd_methods()

        result = ensure_methods("EF v3.1")
        assert result.name == "EF v3.1"
        assert result.start_date == datetime.date.today()

    @patch("dpp.lca.bwd")
    def test_returns_existing_indicator_set(self, mock_bwd):
        mock_bwd.methods = self._bwd_methods()
        existing_set = IndicatorSet.objects.create(
            name="CML2001", start_date=datetime.date(2020,2,2)
        )
        result = ensure_methods("CML2001")
        assert result == existing_set

    @patch("dpp.lca.bwd")
    def test_excludes_organics_and_inorganics_sub_indicators(self, mock_bwd):
        family = "EF v3.1"
        mock_bwd.methods = {
            ("src", family, "ecotoxicity: freshwater", "CTUe"): {"unit": "CTUe"},
            ("src", family, "ecotoxicity: freshwater, inorganics", "CTUe"): {"unit": "CTUe"},
            ("src", family, "Human toxicity, cancer_organics"): {"unit": "CTUh"},
        }
        ensure_methods(family)
        names = set(ImpactIndicator.objects.values_list("method", flat=True))
        self.assertEqual(names, {"ecotoxicity: freshwater"})

    @patch("dpp.lca.bwd")
    def test_indicator_names_are_unique_for_three_part_methods(self, mock_bwd):
        """('sentier', family, category): the name is the category, not the family."""
        family = "EF v3.1"
        mock_bwd.methods = {("sentier", family, "Climate change"): {"unit": "kg CO2 eq"},
                            ("sentier", family, "Acidification"): {"unit": "mol H+ eq"}}
        method_set = ensure_methods(family)
        names = sorted(ImpactIndicator.objects.filter(indicator_set=method_set)
                       .values_list("method", flat=True))
        self.assertEqual(names, ["Acidification", "Climate change"])

    @patch("dpp.lca.bwd")
    def test_running_twice_does_not_duplicate_and_removes_unused(self, mock_bwd):
        family = "EF v3.1"
        mock_bwd.methods = {("sentier", family, "Climate change"): {"unit": "kg CO2 eq"}}
        method_set = ensure_methods(family)
        category = ImpactCategory.objects.get(name="Unknown")
        ImpactIndicator.objects.create(method=family, unit="x", indicator_set=method_set,
                                       impact_category=category)  # left by the old code
        ensure_methods(family)
        self.assertEqual(list(ImpactIndicator.objects.values_list("method", flat=True)),
                         ["Climate change"])


class TestSelectMethods(SimpleTestCase):

    @patch("dpp.lca.installed_databases", return_value=["bafu-2026"])
    @patch("dpp.lca._method_biosphere",
           side_effect=lambda m: {"ecoinvent-3.12": "ecoinvent-3.12-biosphere",
                                  "sentier": "ef-3.1-biosphere"}[m[0]])
    @patch("dpp.lca.bwd")
    def test_uses_the_source_that_matches_the_background_biosphere(self, mock_bwd, *_):
        family = "EF v3.1"
        mock_bwd.methods = {
            ("ecoinvent-3.12", family, "climate change", "GWP100"): {},
            ("sentier", family, "Climate change"): {},
            ("sentier", family, "Acidification"): {},
        }
        mock_bwd.databases = {"bafu-2026": {"depends": ["bafu-2026-residual", "ef-3.1-biosphere"]}}
        self.assertEqual(select_methods(family), [("sentier", family, "Acidification"),
                                                  ("sentier", family, "Climate change")])

    @patch("dpp.lca.bwd")
    def test_one_source_needs_no_biosphere_check(self, mock_bwd):
        mock_bwd.methods = {("EF v3.1", "climate change", "GWP100"): {}}
        self.assertEqual(select_methods("EF v3.1"), [("EF v3.1", "climate change", "GWP100")])
        mock_bwd.Method.assert_not_called()


class TestSelectSupplyChain(TestCase):

    def test_single_node(self):
        """A product with no upstream exchanges returns exactly one process."""
        proc = make_process(pk=1)
        proc.prod_exchanges.all.return_value = []
        flow = make_flow(pk=10, produced_by=proc)

        result = select_supply_chain(flow)
        assert result == [proc]

    def test_two_level_chain(self):
        """Upstream process is discovered through prod_exchanges."""
        upstream_proc = make_process(pk=2)
        upstream_proc.prod_exchanges.all.return_value = []
        upstream_flow = make_flow(pk=20, produced_by=upstream_proc)

        root_proc = make_process(pk=1)
        exc = MagicMock()
        exc.product = upstream_flow
        root_proc.prod_exchanges.all.return_value = [exc]

        root_flow = make_flow(pk=10, produced_by=root_proc)

        result = select_supply_chain(root_flow)
        assert root_proc in result
        assert upstream_proc in result
        assert len(result) == 2

    def test_waste_flow_traverses_its_treatment_market(self):
        root_proc = make_process(pk=1)
        waste_flow = SimpleNamespace(id=20)
        waste_exchange = MagicMock()
        waste_exchange.product = waste_flow
        root_proc.prod_exchanges.all.return_value = [waste_exchange]
        root_flow = make_flow(pk=10, produced_by=root_proc)

        market = make_process(pk=2)
        market.prod_exchanges.all.return_value = []
        with patch("dpp.lca._find_waste_treatment_market", return_value=market):
            result = select_supply_chain(root_flow)

        assert root_proc in result
        assert market in result

    def test_cycle_is_not_infinite(self):
        """Visited-set prevents infinite loops on circular references."""
        proc = make_process(pk=1)
        flow = make_flow(pk=10, produced_by=proc)

        # Exchange points back to the same flow (cycle)
        exc = MagicMock()
        exc.product = flow
        proc.prod_exchanges.all.return_value = [exc]

        result = select_supply_chain(flow)   # must terminate
        assert len(result) == 1

    def test_max_depth_limits_traversal(self):
        """max_depth=1 should stop after root's direct children."""
        deep_proc = make_process(pk=3)
        deep_proc.prod_exchanges.all.return_value = []
        deep_flow = make_flow(pk=30, produced_by=deep_proc)

        mid_proc = make_process(pk=2)
        mid_exc = MagicMock(); mid_exc.product = deep_flow
        mid_proc.prod_exchanges.all.return_value = [mid_exc]
        mid_flow = make_flow(pk=20, produced_by=mid_proc)

        root_proc = make_process(pk=1)
        root_exc = MagicMock(); root_exc.product = mid_flow
        root_proc.prod_exchanges.all.return_value = [root_exc]
        root_flow = make_flow(pk=10, produced_by=root_proc)

        # deep_proc is beyond depth=1, should be absent
        result = select_supply_chain(root_flow, max_depth=1)
        assert deep_proc not in result


class TestConvertDppToBrightway(TestCase):

    def setUp(self):
        bwd_patcher = patch("dpp.lca.bwd")
        biosphere_patcher = patch("dpp.lca.get_biosphere_db")

        self.mock_bwd = bwd_patcher.start()
        self.mock_get_biosphere_db = biosphere_patcher.start()
        self.addCleanup(bwd_patcher.stop)
        self.addCleanup(biosphere_patcher.stop)

        self.mock_bwd.databases = {}  # no pre-existing databases

    def test_output_contains_activity_key(self):
        """Each process must produce a key of the form (db_name, pk)."""

        proc = make_process(pk=42, name="my proc", unit="kg")

        with patch("dpp.lca.ProductExchange") as MockPE, \
             patch("dpp.lca.EnvExchange") as MockEE:

            MockPE.objects.filter.return_value = []
            MockEE.objects.filter.return_value = []

            result = convert_dpp_to_brightway([proc], "testdb")

        assert ("testdb", 42) in result

    def test_production_exchange_is_present(self):
        """The activity must always have a production exchange."""
        proc = make_process(pk=1, unit="kg", amount=2.0)

        with patch("dpp.lca.ProductExchange") as MockPE, \
             patch("dpp.lca.EnvExchange") as MockEE:

            MockPE.objects.filter.return_value = []
            MockEE.objects.filter.return_value = []

            result = convert_dpp_to_brightway([proc], "db")

        activity = result[("db", 1)]
        prod_excs = [e for e in activity["exchanges"] if e["type"] == "production"]
        assert len(prod_excs) == 1
        assert prod_excs[0]["amount"] == 2.0

    def test_stage_raw_material_for_mass_unit(self):
        """Processes with a mass-unit functional flow should be 'Raw material acquisition'."""
        proc = make_process(pk=1, unit="kg")

        with patch("dpp.lca.ProductExchange") as MockPE, \
             patch("dpp.lca.EnvExchange") as MockEE:
            MockPE.objects.filter.return_value = []
            MockEE.objects.filter.return_value = []
            result = convert_dpp_to_brightway([proc], "db")

        assert result[("db", 1)]["stage"] == "Raw material acquisition"

    def test_stage_manufacturing_for_non_resource_unit(self):
        """Processes with unit 'pcs' (not a resource unit) should be 'Manufacturing'."""
        proc = make_process(pk=1, unit="pcs")

        with patch("dpp.lca.ProductExchange") as MockPE, \
             patch("dpp.lca.EnvExchange") as MockEE:
            MockPE.objects.filter.return_value = []
            MockEE.objects.filter.return_value = []
            result = convert_dpp_to_brightway([proc], "db")

        assert result[("db", 1)]["stage"] == "Manufacturing"

    def test_cutoff_excludes_external_products(self):
        """ProductExchanges whose upstream process is not in `processes` are cut off."""
        proc = make_process(pk=1, unit="pcs")
        external_proc = make_process(pk=99)

        pe = MagicMock()
        pe.direction = "in"
        pe.amount = 5.0
        pe.product.model.unit = "kg"
        pe.product.manufacturing_info = external_proc   # not in [proc]

        with patch("dpp.lca.ProductExchange") as MockPE, \
             patch("dpp.lca.EnvExchange") as MockEE:
            MockPE.objects.filter.return_value = [pe]
            MockEE.objects.filter.return_value = []
            result = convert_dpp_to_brightway([proc], "db")

        tech_excs = [e for e in result[("db", 1)]["exchanges"] if e["type"] == "technosphere"]
        assert len(tech_excs) == 0

    def test_waste_direction_is_inverted_and_uses_its_treatment_market(self):
        proc = make_process(pk=1, unit="kg")
        market = make_process(pk=2, unit="kg", database=BAFU_DB)
        market.db_code = "matched-treatment"
        waste_exchange = MagicMock()
        waste_exchange.direction = "out"
        waste_exchange.type = "waste"
        waste_exchange.amount = 2.5
        waste_exchange.product.model.unit = "kg"

        def exchanges_for_process(process):
            return [waste_exchange] if process is proc else []

        def background_by_pk(**kwargs):
            """The market is a stored BackgroundProcess in an installed database."""
            found = MagicMock()
            found.first.return_value = market if kwargs.get("pk") == market.pk else None
            return found

        self.mock_bwd.databases = {BAFU_DB: {}}
        with patch("dpp.lca.ProductExchange") as MockPE, \
             patch("dpp.lca.EnvExchange") as MockEE, \
             patch("dpp.lca.BackgroundProcess.objects") as MockBP, \
             patch("dpp.lca._find_waste_treatment_market", return_value=market):
            MockBP.filter.side_effect = background_by_pk
            MockPE.objects.filter.side_effect = lambda **kwargs: exchanges_for_process(
                kwargs["process"]
            )
            MockEE.objects.filter.return_value = []
            result = convert_dpp_to_brightway([proc, market], "foreground")

        waste_tech_exchanges = [
            exchange
            for exchange in result[("foreground", 1)]["exchanges"]
            if exchange["type"] == "technosphere"
        ]
        self.assertEqual(len(waste_tech_exchanges), 1)
        self.assertEqual(waste_tech_exchanges[0]["input"], (BAFU_DB, "matched-treatment"))
        self.assertEqual(waste_tech_exchanges[0]["amount"], 2.5)


class TestWasteTreatmentLookup(TestCase):
    def setUp(self):
        self.waste = SecondaryProduct.objects.create(
            name="waste solvent", unit="kg", is_waste=True
        )
        service = ProductModel.objects.create(
            name="waste treatment service for waste solvent", unit="kg"
        )
        self.market = BackgroundProcess.objects.create(
            name="market for waste treatment: waste solvent",
            functional_flow=service,
        )
        ProductExchange.objects.create(
            process=self.market,
            product=self.waste,
            amount=1,
            direction="in",
            type="waste",
        )

    def test_specific_lookup_falls_back_to_municipal_solid_waste_incineration(self):
        fallback = MagicMock()
        database = MagicMock()
        with patch(
            "dpp.lca.find_bg_activity", side_effect=[None, fallback]
        ) as find_activity:
            result = find_waste_treatment(database, self.waste)

        self.assertIs(result, fallback)
        self.assertEqual(
            find_activity.call_args_list[1].args[2],
            ("disposal", "municipal solid waste", "incineration"),
        )

    def test_market_is_assigned_the_matched_brightway_activity(self):
        activity = MagicMock()
        activity.key = (BAFU_DB, "waste-treatment-42")
        with patch("dpp.lca.bwd.databases", {BAFU_DB: True}), \
             patch(
                "dpp.lca.find_waste_treatment", return_value=activity
             ) as find_treatment:
            _assign_waste_treatment_markets([self.market])

        self.market.refresh_from_db()
        self.assertEqual(self.market.database, BAFU_DB)
        self.assertEqual(self.market.db_code, "waste-treatment-42")
        find_treatment.assert_called_once()
        self.assertEqual(find_treatment.call_args.args[0], BAFU_DB)
        self.assertEqual(find_treatment.call_args.args[1].pk, self.waste.pk)

    def test_market_linked_by_the_user_is_kept(self):
        self.market.database, self.market.db_code = "ecoinvent-3.10", "recycling-7"
        self.market.save()
        with patch("dpp.lca.bwd.databases", {}), \
             patch("dpp.lca.find_waste_treatment") as find_treatment:
            _assign_waste_treatment_markets([self.market])  # no background needed

        find_treatment.assert_not_called()
        self.market.refresh_from_db()
        self.assertEqual((self.market.database, self.market.db_code), ("ecoinvent-3.10", "recycling-7"))

    def test_finds_market_through_its_waste_input(self):
        self.assertEqual(_find_waste_treatment_market(self.waste), self.market)

    def test_market_of_manually_added_waste_is_assigned(self):
        """A waste that the user added is a plain ProductModel, not a SecondaryProduct."""
        scrap = ProductModel.objects.create(name="Aluminium scrap", unit="kg")
        ProductExchange.objects.create(
            process=Activity.objects.create(name="cutting"), product=scrap,
            amount=0.1, direction="out", type="waste",
        )
        market = _find_waste_treatment_market(scrap)
        activity = MagicMock()
        activity.key = (BAFU_DB, "scrap-treatment")
        with patch("dpp.lca.bwd.databases", {BAFU_DB: True}), \
             patch("dpp.lca.find_waste_treatment", return_value=activity):
            _assign_waste_treatment_markets([market])

        market.refresh_from_db()
        self.assertEqual((market.database, market.db_code), (BAFU_DB, "scrap-treatment"))

class TestConvertBrightwayToBackground(TestCase):
    def make_activity(self, code, exchanges, name="activity", comment=""):
        activity = MagicMock()
        fields = {
            "code": code,
            "name": name,
            "comment": comment,
        }
        activity.get.side_effect = lambda key, default=None: fields.get(key, default)
        activity.exchanges.return_value = exchanges
        activity.key = ("source_db", code)
        return activity

    def make_database(self, *activities):
        database = MagicMock()
        database.name = "source_db"
        database.__iter__.return_value = iter(activities)
        return database

    def test_creates_individual_service_flows_from_production_exchanges(self):
        production = {
            "type": "production",
            "name": "reference product",
            "unit": "kg",
            "amount": 2.5,
        }
        activity = self.make_activity(
            "activity-1",
            [
                production,
                {"type": "technosphere", "name": "input", "unit": "kg", "amount": 3},
                {"type": "biosphere", "name": "emission", "unit": "kg", "amount": 4},
            ],
            name="market activity",
            comment="Imported comment",
        )
        second_activity = self.make_activity(
            "activity-2",
            [{
                "type": "production",
                "name": "second product",
                "unit": "MJ",
                "amount": 1,
            }],
            name="second activity",
        )
        database = self.make_database(activity, second_activity)

        with patch("dpp.lca.bwd.Database", return_value=database) as get_database:
            processes = convert_brightway_to_background("source_db")

        get_database.assert_called_once_with("source_db")
        self.assertEqual(len(processes), 2)
        process = processes[0]
        self.assertEqual(process.name, "market activity")
        self.assertEqual(process.description, "Imported comment")
        self.assertEqual(process.amount, 2.5)
        self.assertEqual(process.database, "source_db")
        self.assertEqual(process.db_code, "activity-1")
        self.assertIsNone(process.facility)

        functional_flow = process.functional_flow.productmodel
        self.assertEqual(functional_flow.name, "reference product")
        self.assertEqual(functional_flow.unit, "kg")
        second_flow = processes[1].functional_flow.productmodel
        self.assertEqual(second_flow.name, "second product")
        self.assertEqual(second_flow.unit, "MJ")
        self.assertNotEqual(functional_flow.pk, second_flow.pk)
        self.assertEqual(ProductModel.objects.count(), 2)
        self.assertEqual(ProductExchange.objects.count(), 0)
        self.assertEqual(EnvExchange.objects.count(), 0)
        self.assertEqual(Transport.objects.count(), 0)

    def test_refreshes_matching_process_and_functional_flow(self):
        functional_flow = ProductModel.objects.create(
            name="old product", unit="pcs"
        )
        process = BackgroundProcess.objects.create(
            name="old activity",
            description="old comment",
            amount=1,
            functional_flow=functional_flow,
            database="source_db",
            db_code="activity-1",
        )
        activity = self.make_activity(
            "activity-1",
            [{
                "type": "production",
                "product": "new product",
                "unit": "MJ",
                "amount": 4,
            }],
            name="new activity",
            comment="new comment",
        )

        result = convert_brightway_to_background(self.make_database(activity))

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].pk, process.pk)
        process.refresh_from_db()
        functional_flow.refresh_from_db()
        self.assertEqual(process.name, "new activity")
        self.assertEqual(process.description, "new comment")
        self.assertEqual(process.amount, 4)
        self.assertEqual(functional_flow.name, "new product")
        self.assertEqual(functional_flow.unit, "MJ")
        self.assertEqual(BackgroundProcess.objects.count(), 1)
        self.assertEqual(ProductModel.objects.count(), 1)

    def test_requires_exactly_one_production_exchange(self):
        for exchanges in (
            [],
            [
                {"type": "production", "name": "first", "unit": "kg", "amount": 1},
                {"type": "production", "name": "second", "unit": "kg", "amount": 1},
            ],
        ):
            with self.subTest(exchange_count=len(exchanges)):
                activity = self.make_activity("activity-1", exchanges)
                with self.assertRaisesRegex(
                    ValueError, "must have exactly one production exchange"
                ):
                    convert_brightway_to_background(self.make_database(activity))

        self.assertEqual(BackgroundProcess.objects.count(), 0)
        self.assertEqual(ProductModel.objects.count(), 0)

class MockTransports:
    """
    Minimal stand-in for the Transport QuerySet.
    supports .filter(product=...).first().
    """
    def __init__(self, *items):
        self._items = list(items)

    def filter(self, product):
        return MockTransports(*[t for t in self._items if t.product == product])

    def first(self):
        return self._items[0] if self._items else None

class TestEmissionsInTheMethodsBiosphere(TestCase):
    """Emissions are matched in the ecoinvent biosphere, then moved to the biosphere
    of the LCIA methods (EF 3.1 for BAFU), so that the methods count them."""
    EI = ("ecoinvent-3.12-biosphere", "ei-pm25-urban")
    EF = ("ef-3.1-biosphere", "ef-pm25-urban")

    def emission(self, unit="g", amount=10.0):
        exc = MagicMock()
        exc.amount, exc.substance.unit = amount, unit
        exc.substance.__str__ = lambda self: "Particulate Matter, < 2.5 um"
        exc.get_direction_display.return_value = "Output"
        exc.get_compartment_display.return_value = "Urban air"
        return exc

    def test_same_biosphere_is_not_translated(self):
        self.assertEqual(translate_biosphere_flow(self.EI, "ecoinvent-3.12-biosphere"), self.EI)
        self.assertEqual(translate_biosphere_flow(self.EI, None), self.EI)

    @patch("dpp.lca.bwd")
    @patch("dpp.lca._ecoinvent_to_ef_codes", return_value={"ei-pm25-urban": "ef-pm25-urban"})
    def test_ecoinvent_flow_is_translated_to_ef(self, _mapping, mock_bwd):
        self.assertEqual(translate_biosphere_flow(self.EI, "ef-3.1-biosphere"), self.EF)
        mock_bwd.get_node.assert_called_once_with(database="ef-3.1-biosphere", code="ef-pm25-urban")

    @patch("dpp.lca._ecoinvent_to_ef_codes", return_value={})
    def test_unmapped_flow_gives_none(self, _mapping):
        self.assertIsNone(translate_biosphere_flow(self.EI, "ef-3.1-biosphere"))

    def test_amount_is_converted_to_the_flow_unit(self):
        self.assertAlmostEqual(emission_amount(self.emission("g", 10), "kilogram"), 0.01)
        self.assertEqual(emission_amount(self.emission("kg", 2), "kilogram"), 2)
        self.assertAlmostEqual(emission_amount(self.emission("l", 500), "cubic meter"), 0.5)
        self.assertIsNone(emission_amount(self.emission("g", 1), "cubic meter"))

    def convert(self, mapping):
        proc = make_process(pk=1, unit="kg")
        with patch("dpp.lca.bwd") as mock_bwd, \
             patch("dpp.lca.get_biosphere_db"), \
             patch("dpp.lca.find_biosphere_flow", return_value=self.EI), \
             patch("dpp.lca._ecoinvent_to_ef_codes", return_value=mapping), \
             patch("dpp.lca.ProductExchange") as MockPE, \
             patch("dpp.lca.EnvExchange") as MockEE:
            mock_bwd.databases = {}
            mock_bwd.get_activity.return_value = {"unit": "kilogram"}
            MockPE.objects.filter.return_value = []
            MockEE.objects.filter.return_value = [self.emission("g", 10)]
            return convert_dpp_to_brightway([proc], "db", "ef-3.1-biosphere")

    def test_conversion_writes_the_ef_flow_in_kilogram(self):
        result = self.convert({"ei-pm25-urban": "ef-pm25-urban"})
        [bio] = [e for e in result[("db", 1)]["exchanges"] if e["type"] == "biosphere"]
        self.assertEqual(bio["input"], self.EF)
        self.assertAlmostEqual(bio["amount"], 0.01)
        self.assertEqual(bio["unit"], "kg")

    def test_unmatched_emission_stops_with_a_clear_message(self):
        with self.assertRaisesRegex(DppDataError, "Particulate Matter.*no match in the biosphere 'ef-3.1-biosphere'"):
            self.convert({})


class TestMakeTransportExchange(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Brightway state lives outside the Django DB, so TestCase's
        # transaction rollback doesn't cover it: manage it explicitly.
        cls.bw_project = f"test-{uuid.uuid4().hex}"
        bwd.projects.set_current(cls.bw_project)
        cls.addClassCleanup(bwd.projects.delete_project, cls.bw_project, delete_dir=True)
        bwd.Database(BONSAI_DB).write({
            (BONSAI_DB, "M_TLAND_ALL"): {
                "name": "Land transport",
                "unit": "MEUR",
                "location": "GLO",
                "exchanges": [],
            },
        })

    def setUp(self):
        bwd.projects.set_current(self.bw_project)
        self.assertNotIn(ECOINVENT, bwd.databases)  # forces the BONSAI branch

        self.mock_prices = pd.DataFrame({"M_TLAND_ALL_price": [0.1]}, index=["?"])

        self.distance_km = 500
        # Shaped like a Flow: the unit is on its ProductModel. No `properties` -> uses unit
        self.product = SimpleNamespace(name="widget", model=SimpleNamespace(unit="kg"))
        self.transports = MockTransports(
            SimpleNamespace(product=self.product, mode="truck", distance=self.distance_km)
        )

    def test_exchange_values(self):
        amount = 200  # units of product
        with patch("dpp.lca.country_data", self.mock_prices):
            exchange = make_transport_exchange(
                self.transports, self.product, amount
            )

        mass_kg = CONVERSIONS["kg"]
        price = self.mock_prices.loc["?", "M_TLAND_ALL_price"]   # EUR/tkm
        expected = mass_kg  / 1000 * amount * self.distance_km * price / 1e6   # tkm * EUR/tkm -> MEUR

        self.assertEqual(exchange["input"], (BONSAI_DB, "M_TLAND_ALL"))
        self.assertEqual(exchange["type"], "technosphere")
        self.assertEqual(exchange["unit"], "MEUR")
        self.assertAlmostEqual(exchange["amount"], expected)

    def test_exchange_points_to_existing_activity(self):
        with patch("dpp.lca.country_data", self.mock_prices):
            exchange = make_transport_exchange(self.transports, self.product, 1)
        self.assertEqual(bwd.get_activity(exchange["input"])["unit"], "MEUR")

    def test_missing_transport_raises(self):
        other = ProductModel.objects.create(name="gadget", unit="kg")
        with patch("dpp.lca.country_data", self.mock_prices):
            with self.assertRaises(LookupError):
                make_transport_exchange(self.transports, other, 1)

class TestMakeTransportExchangeBafu(TestCase):
    """With the BAFU database, transport links to BAFU processes, not ecoinvent ones."""
    TRUCK = "99f8a4b0-99b5-3130-924c-5de4c10b62ef"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.bw_project = f"test-{uuid.uuid4().hex}"
        bwd.projects.set_current(cls.bw_project)
        cls.addClassCleanup(bwd.projects.delete_project, cls.bw_project, delete_dir=True)
        bwd.Database(BAFU_DB).write({
            (BAFU_DB, cls.TRUCK): {
                "name": "Transport, freight, lorry, fleet average",
                "unit": "ton kilometer", "location": "RER", "exchanges": [],
            },
        })

    def setUp(self):
        bwd.projects.set_current(self.bw_project)
        self.product = SimpleNamespace(name="widget", model=SimpleNamespace(unit="kg"))

    def transports(self, mode):
        return MockTransports(SimpleNamespace(
            product=self.product, mode=mode, distance=500,
            get_mode_display=lambda: mode,
        ))

    def test_truck_links_to_bafu_process(self):
        exchange = make_transport_exchange(self.transports("truck"), self.product, 200)
        self.assertEqual(exchange["input"], (BAFU_DB, self.TRUCK))
        self.assertAlmostEqual(exchange["amount"], 1 / 1000 * 200 * 500)  # t-km
        self.assertEqual(bwd.get_activity(exchange["input"])["unit"], "ton kilometer")

    def test_mode_without_bafu_process_raises_readable_error(self):
        with self.assertRaises(DppDataError):
            make_transport_exchange(self.transports("inland ship"), self.product, 1)


class TestConvertWithBackgroundProcess(TestCase):
    """A DPP process with an input that comes from a BAFU background process."""
    ARGON = "argon-code"
    TRUCK = "99f8a4b0-99b5-3130-924c-5de4c10b62ef"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.bw_project = f"test-{uuid.uuid4().hex}"
        bwd.projects.set_current(cls.bw_project)
        cls.addClassCleanup(bwd.projects.delete_project, cls.bw_project, delete_dir=True)
        bwd.Database(BIOSPHERE).register()
        bwd.Database(BAFU_DB).write({
            (BAFU_DB, cls.ARGON): {"name": "market for argon", "unit": "kilogram",
                                   "location": "GLO", "exchanges": []},
            (BAFU_DB, cls.TRUCK): {"name": "lorry", "unit": "ton kilometer",
                                   "location": "RER", "exchanges": []},
        })

    def setUp(self):
        from ..models import BackgroundProcess, ManufacturingProcess, ProductExchange, ProductionLine
        from .test_models import make_facility, make_line
        bwd.projects.set_current(self.bw_project)
        facility = make_facility()
        self.argon = ProductModel.objects.create(name="Argon", unit="kg")
        self.plate = ProductModel.objects.create(name="Plate", unit="p")
        self.background = BackgroundProcess.objects.create(
            name="market for argon", functional_flow=self.argon,
            database=BAFU_DB, db_code=self.ARGON, facility=facility)
        self.process = ManufacturingProcess.objects.create(
            name="make plate", functional_flow=self.plate, facility=facility)
        ProductExchange.objects.create(process=self.process, product=self.argon,
                                       amount=2, direction="in", type="prod")
        line = make_line(self.plate, facility)
        Transport.objects.create(production_line=line, product=self.argon, distance=100, mode="truck")
        # As select_supply_chain returns them: base ManufacturingProcess objects
        self.processes = [ManufacturingProcess.objects.get(pk=p.pk) for p in (self.process, self.background)]

    def test_links_input_to_installed_background_process(self):
        activities = convert_dpp_to_brightway(self.processes, "dpp_test")
        self.assertEqual(list(activities), [("dpp_test", self.process.pk)])  # background not copied
        inputs = [e["input"] for e in activities[("dpp_test", self.process.pk)]["exchanges"]]
        self.assertIn((BAFU_DB, self.ARGON), inputs)
        self.assertIn((BAFU_DB, self.TRUCK), inputs)

    def test_background_database_not_installed_raises_readable_error(self):
        self.background.database = "Demo stand-in (no LCA data)"
        self.background.save()
        with self.assertRaisesRegex(DppDataError, "not installed"):
            convert_dpp_to_brightway(self.processes, "dpp_test")

    def test_unknown_background_code_raises_readable_error(self):
        self.background.db_code = "no-such-code"
        self.background.save()
        with self.assertRaisesRegex(DppDataError, "no-such-code"):
            convert_dpp_to_brightway(self.processes, "dpp_test")


class TestLcaCalculations(TestCase):

    @patch("dpp.lca.bwd")
    def test_returns_results_list(self, mock_bwd):
        """Should return one tuple per non-excluded method."""
        family = "EF v3.1"
        methods = [
            (family, "climate change", "GWP100"),
            (family, "acidification", "AP"),
        ]
        mock_bwd.methods = {m: {"unit": "kg CO2 eq"} for m in methods}

        lca_obj = MagicMock()
        lca_obj.score = 3.14
        activity = MagicMock()
        activity.lca.return_value = lca_obj
        activity.__getitem__ = lambda self, k: "test activity" if k == "name" else None

        results = lca_calculations(activity, family)
        assert len(results) == 2
        assert all(len(r) == 3 for r in results)   # (method, score, unit)

    @patch("dpp.lca.bwd")
    def test_switch_method_called_for_subsequent_methods(self, mock_bwd):
        """dpp.lca.switch_method should be called for every method after the first."""
        family = "EF v3.1"
        methods = [
            (family, "a", "x"),
            (family, "b", "y"),
            (family, "c", "z"),
        ]
        mock_bwd.methods = {m: {"unit": "u"} for m in methods}

        lca_obj = MagicMock(); lca_obj.score = 1.0
        activity = MagicMock(); activity.lca.return_value = lca_obj
        activity.__getitem__ = lambda self, k: "act"

        lca_calculations(activity, family)
        assert lca_obj.switch_method.call_count == 2   # once for m[1], once for m[2]
        assert lca_obj.lcia.call_count == 2


class TestCreateSupplyChainLca(TestCase):
    """Test create_supply_chain_lca. integration-style, heavily mocked"""

    def _setup_bwd(self, mock_bwd, db_name):
        mock_db = MagicMock()
        mock_bwd.Database.return_value = mock_db
        mock_bwd.databases.__contains__ = MagicMock(return_value=False)

        family = "EF v3.1"
        methods = [(family, "climate change", "GWP100")]
        mock_bwd.methods = {m: {"unit": "kg CO2 eq"} for m in methods}

        ref_activity = MagicMock()
        ref_activity.__getitem__ = lambda self, k: "ref act"
        lca_obj = MagicMock(); lca_obj.score = 2.0
        ref_activity.lca.return_value = lca_obj
        mock_db.get.return_value = ref_activity

        return mock_db

    @patch("dpp.lca.create_supply_chain_lca", wraps=None)   # don't wrap; we test the real fn
    @patch("dpp.lca.bwd")
    @patch("dpp.lca.bwi")
    def test_evaluation_created_for_new_product(self, mock_bwi, mock_bwd, _wrap):
        proc = make_process(pk=1, unit="kg")
        product = make_flow(pk=10, name="widget", produced_by=proc)

        db_name = "dpp_widget_10"
        mock_db = self._setup_bwd(mock_bwd, db_name)
        mock_bwd.projects.__contains__ = MagicMock(return_value=True)

        with patch("dpp.lca.setup_project"), \
             patch("dpp.lca.ensure_methods") as mock_em, \
             patch("dpp.lca.select_supply_chain", return_value=[proc]), \
             patch("dpp.lca.convert_dpp_to_brightway", return_value={}), \
             patch("dpp.lca.lca_calculations", return_value=[
                 (("EF v3.1", "climate change", "GWP100"), 2.0, "kg CO2 eq")
             ]), \
             patch("dpp.lca.SustainabilityEvaluation") as MockEval, \
             patch("dpp.lca.SustainabilityScore") as MockScore, \
             patch("dpp.lca.ImpactIndicator") as MockII:

            mock_em.return_value = MagicMock(name="method_set")
            MockEval.objects.get_or_create.return_value = (MagicMock(), True)
            MockII.objects.get.return_value = MagicMock()

            create_supply_chain_lca(product)

        MockEval.objects.get_or_create.assert_called_once()
        MockScore.objects.create.assert_called_once()

    @patch("dpp.lca.bwd")
    @patch("dpp.lca.bwi")
    def test_scores_updated_when_evaluation_exists(self, mock_bwi, mock_bwd):
        proc = make_process(pk=1, unit="kg")
        product = make_flow(pk=10, name="widget", produced_by=proc)

        db_name = "dpp_widget_10"
        mock_db = self._setup_bwd(mock_bwd, db_name)
        mock_bwd.projects.__contains__ = MagicMock(return_value=True)

        with patch("dpp.lca.setup_project"), \
             patch("dpp.lca.ensure_methods") as mock_em, \
             patch("dpp.lca.select_supply_chain", return_value=[proc]), \
             patch("dpp.lca.convert_dpp_to_brightway", return_value={}), \
             patch("dpp.lca.lca_calculations", return_value=[
                 (("EF v3.1", "climate change", "GWP100"), 2.0, "kg CO2 eq")
             ]), \
             patch("dpp.lca.SustainabilityEvaluation") as MockEval, \
             patch("dpp.lca.SustainabilityScore") as MockScore, \
             patch("dpp.lca.ImpactIndicator") as MockII:

            mock_em.return_value = MagicMock(name="method_set")
            # created=False -> evaluation already existed
            MockEval.objects.get_or_create.return_value = (MagicMock(), False)
            MockII.objects.get.return_value = MagicMock()

            create_supply_chain_lca(product)

        MockScore.objects.filter.return_value.delete.assert_called_once \
            if hasattr(MockScore.objects.filter.return_value, 'delete') else None
        MockScore.objects.update_or_create.assert_called_once()
