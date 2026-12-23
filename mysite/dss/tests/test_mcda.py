"""The MCDA itself (mcda.py) and its configuration."""
import logging

from django.test import TestCase
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from mysite.utils import UncertainValue

from ..mcda import (
    has_uncertain_performances,
    mcda,
    McdaConfig,
    preference_difference,
    promethee_like_preference,
    promethee_linear_preference,
    sample_performance_matrix,
    set_fixed_weights,
    veto_is_triggered,
    WeightConstraints,
)
from ..models import Criterion, CritGroup, DecisionMatrix, McdaSession
from .helpers import uncertain_mapping


logger = logging.getLogger(__name__)
logger.setLevel('DEBUG')
logging.getLogger('django.db.backends').setLevel(logging.WARNING)


class TestMcdaUncertainValues(TestCase):

    def test_performance_sampling_uses_uncertain_value_bounds(self):
        df = pd.DataFrame(
            {"criterion": [UncertainValue(2), UncertainValue(4, 8)]},
            index=["certain", "uncertain"],
        )

        self.assertTrue(has_uncertain_performances(df))
        sampled = sample_performance_matrix(df, np.random.default_rng(42))
        self.assertEqual(sampled.loc["certain", "criterion"], 2)
        self.assertGreaterEqual(sampled.loc["uncertain", "criterion"], 4)
        self.assertLessEqual(sampled.loc["uncertain", "criterion"], 8)

    def test_fixed_weights_use_uncertain_value_means(self):
        config = McdaConfig(
            df=pd.DataFrame({"first": [1], "second": [2]}),
            directions={"first": "max", "second": "max"},
            scenario="deterministic",
            method="simple",
            weight_mode="flat",
            criteria=["first", "second"],
            constraints=WeightConstraints(
                criterion={
                    "first": UncertainValue(1, 3),
                    "second": UncertainValue(1),
                }
            ),
        )

        set_fixed_weights(config)

        self.assertAlmostEqual(config._weights["first"], 2 / 3)
        self.assertAlmostEqual(config._weights["second"], 1 / 3)

    def test_certain_performances_do_not_activate_uncertainty(self):
        df = pd.DataFrame(
            {"criterion": [UncertainValue(4), UncertainValue(8)]},
            index=["first", "second"],
        )

        self.assertFalse(has_uncertain_performances(df))

    def test_session_config_converts_json_values_to_uncertain_values(self):
        session = McdaSession.objects.create(
            scenario="bounded",
            method="promethee",
            weight_mode="hierarchical",
            veto_type="no",
            group_weights={"group": [0.2, 0.8]},
            local_weights={"group": {"criterion": 1.0}},
            thresholds={"criterion": [0.0, 1.0]},
            n_samples=10,
        )
        group = CritGroup.objects.create(session=session, name="group")
        Criterion.objects.create(
            session=session,
            name="criterion",
            group=group,
            direction="max",
        )
        DecisionMatrix.objects.create(
            session=session,
            name="first",
            values={"criterion": 2.0},
        )
        DecisionMatrix.objects.create(
            session=session,
            name="second",
            values={"criterion": [3.0, 5.0]},
        )

        config = session.build_config()

        self.assertEqual(config.df.loc["first", "criterion"], UncertainValue(2.0))
        self.assertEqual(config.df.loc["second", "criterion"], UncertainValue(3.0, 5.0))
        assert(config.constraints.group["group"] == UncertainValue(0.2, 0.8))
        self.assertEqual(
            config.constraints.local["group"]["criterion"], UncertainValue(1.0)
        )
        self.assertEqual(config.thresholds["criterion"], UncertainValue(0.0, 1.0))


class AbsoluteThresholdTests(TestCase):
    """Differences, and so thresholds, are absolute, in the unit of the criterion."""

    def test_max_and_min_criteria(self):
        self.assertAlmostEqual(preference_difference(100, 90, "max"), 10)
        self.assertAlmostEqual(preference_difference(90, 100, "max"), -10)
        self.assertAlmostEqual(preference_difference(10, 12, "min"), 2)
        self.assertAlmostEqual(preference_difference(12, 10, "min"), -2)

    def test_target_criterion_is_the_distance_to_the_target(self):
        # 48 is 2 from target 50, 45 is 5 from it
        self.assertAlmostEqual(preference_difference(48, 45, 50), 3)
        self.assertAlmostEqual(preference_difference(45, 48, "50"), -3)

    def test_indifference_and_preference_thresholds(self):
        small = preference_difference(100, 95, "max")   # 5
        large = preference_difference(100, 80, "max")   # 20
        self.assertEqual(promethee_like_preference(small, q=10), 0)
        self.assertEqual(promethee_like_preference(large, q=10), 1)
        self.assertAlmostEqual(promethee_linear_preference(large, q=10, p=30), 0.5)
        self.assertEqual(promethee_linear_preference(small, q=0, p=0), 1.0)  # usual criterion

    def test_veto_from_the_threshold_on(self):
        df = pd.DataFrame({"cost": [100.0, 130.0]}, index=["cheap", "expensive"])
        directions = {"cost": "min"}
        # expensive is 30 worse than cheap: a veto of 30 applies (>=), 31 not
        self.assertTrue(veto_is_triggered("expensive", "cheap", df, directions, {"cost": 30}))
        self.assertFalse(veto_is_triggered("expensive", "cheap", df, directions, {"cost": 31}))
        self.assertFalse(veto_is_triggered("cheap", "expensive", df, directions, {"cost": 25}))

    def test_no_veto_without_a_disadvantage_or_threshold(self):
        df = pd.DataFrame({"cost": [100.0, 100.0], "other": [1.0, 2.0]}, index=["a", "b"])
        directions = {"cost": "min", "other": "max"}
        self.assertFalse(veto_is_triggered("a", "b", df, directions, {"cost": 0}))
        self.assertFalse(veto_is_triggered("a", "b", df, directions, {"other": None}))
        self.assertFalse(veto_is_triggered("a", "b", df, directions, {"unused": 1}))

    def test_equal_thresholds_in_promethee(self):
        """[q, q] thresholds (an UncertainValue without a range) work in PROMETHEE."""
        df = pd.DataFrame({"cost": [1.0, 2.0]}, index=["A", "B"]).map(UncertainValue)
        config = McdaConfig(
            df=df, directions={"cost": "min"}, scenario="deterministic", method="promethee",
            weight_mode="equal", groups={"All": ["cost"]}, thresholds={"cost": UncertainValue(0.5, 0.5)},
        )
        results, _, _ = mcda(config)
        plt.close("all")
        self.assertGreater(results["net_flow_scores"].loc["A", "NFS (phi)"], 0)


class PairwiseDiagonalTests(TestCase):
    """An alternative is not compared with itself: NaN on the diagonal of the
    pairwise matrices, without changing the net flows."""

    def config(self, scenario, **extra):
        df = pd.DataFrame(
            [[1.0, 5.0], [2.0, 3.0], [3.0, 4.0]],
            index=["A", "B", "C"], columns=["cost", "quality"],
        ).map(UncertainValue)
        return McdaConfig(
            df=df, directions={"cost": "min", "quality": "max"}, scenario=scenario,
            method="simple", weight_mode="equal", groups={"All": ["cost", "quality"]},
            thresholds={"cost": UncertainValue(0), "quality": UncertainValue(0)},
            n_samples=20, **extra,
        )

    def test_pairwise_preferences(self):
        results, _, _ = mcda(self.config("deterministic"))
        plt.close("all")
        prefs = results["pairwise_prefs"]
        self.assertTrue(np.isnan(np.diag(prefs.to_numpy())).all())
        self.assertFalse(np.isnan(prefs.to_numpy()[~np.eye(3, dtype=bool)]).any())
        flows = results["net_flow_scores"]
        self.assertAlmostEqual(flows["NFS (phi)"].sum(), 0)
        np.testing.assert_allclose(flows.loc[prefs.index, "FOR (phi+)"], prefs.sum(axis=1))

    def test_outranking_probabilities(self):
        results, _, _ = mcda(self.config("random"))
        plt.close("all")
        outrank = results["outrank_probability"]
        self.assertTrue(np.isnan(np.diag(outrank.to_numpy())).all())
        off_diagonal = outrank.to_numpy()[~np.eye(3, dtype=bool)]
        self.assertTrue(((off_diagonal >= 0) & (off_diagonal <= 1)).all())


class McdaTest(TestCase):
    """
    Class for testing an MCDA request,
    including decision matrix and weighting preferences.
    """
    # ============================================================
    # DECISION MATRIX
    # ============================================================

    def test_mcda(self):
        df = pd.DataFrame(
            data=[
                [9.3, 0.0,   0.0, 0.0, 0.0, 1, 0.551, 0.19108, 4.95, 0.0282, 0.00500, 0.000000439, 26.9, 1.91, 0.298],
                [9.3, 0.0,   0.0, 0.0, 0.0, 2, 0.551, 0.19108, 4.63, 0.0265, 0.00501, 0.000000412, 26.5, 1.94, 0.397],
                [0.0, 0.027, 0.2, 0.3, 3.3, 2, 0.396, 0.01072, 15.0, 0.1160, 0.01020, 0.000001270, 52.7, 3.34, 0.592],
                [0.0, 0.027, 0.2, 0.3, 3.3, 3, 0.396, 0.01072, 8.43, 0.0807, 0.00756, 0.000000774, 17.8, 9.38, 0.297],
            ],
            index=["Steel RoW", "Steel RER", "AlLi RoW", "AlLi Canada"],
            columns=[
                "Ni concentration (%)",
                "Li concentration (%)",
                "Mg concentration (%)",
                "Ti concentration (%)",
                "Cu concentration (%)",
                "Operator",
                "Recycled input (kg/kg)",
                "Waste output (kg/kg)",
                "Climate change (GWP100)",
                "Acidification (AE)",
                "Eutrophication Freshwater (P)",
                "Particulate Matter (human health)",
                "LandUse (soil quality index)",
                "WaterUse (m³ world eq deprived)",
                "Ionising radiation (kBq U-235 eq)",
            ],
        )
        df = df.map(UncertainValue)

        # ============================================================
        # CRITERION ORIENTATION
        # ============================================================

        directions = {
            "Ni concentration (%)": "min",
            "Li concentration (%)": "min",
            "Mg concentration (%)": "min",
            "Ti concentration (%)": "min",
            "Cu concentration (%)": "min",
            "Operator": "max",
            "Recycled input (kg/kg)": "max",
            "Waste output (kg/kg)": "min",
            "Climate change (GWP100)": "min",
            "Acidification (AE)": "min",
            "Eutrophication Freshwater (P)": "min",
            "Particulate Matter (human health)": "min",
            "LandUse (soil quality index)": "min",
            "WaterUse (m³ world eq deprived)": "min",
            "Ionising radiation (kBq U-235 eq)": "min",
        }

        # ============================================================
        # CRITERION GROUPS
        # ============================================================

        groups = {
            "CRM": [
                "Ni concentration (%)",
                "Li concentration (%)",
                "Mg concentration (%)",
                "Ti concentration (%)",
                "Cu concentration (%)",
            ],
            "Circularity": [
                "Recycled input (kg/kg)",
                "Waste output (kg/kg)",
            ],
            "Environmental": [
                "Climate change (GWP100)",
                "Acidification (AE)",
                "Eutrophication Freshwater (P)",
                "Particulate Matter (human health)",
                "LandUse (soil quality index)",
                "WaterUse (m³ world eq deprived)",
                "Ionising radiation (kBq U-235 eq)",
            ],
            "Manufacturer": [
                "Operator",
            ]
        }

        # ============================================================
        # CRITERION WEIGHTS
        # ============================================================

        group_weights = {
            "CRM": 0.25,
            "Circularity": 0.25,
            "Environmental": 0.40,
            "Manufacturer": 0.10
        }

        local_weights = {
            "CRM":{
                "Ni concentration (%)": 0.30,
                "Li concentration (%)": 0.20,
                "Mg concentration (%)": 0.15,
                "Ti concentration (%)": 0.15,
                "Cu concentration (%)": 0.20
            },
            "Circularity":{
                "Recycled input (kg/kg)": 0.70,
                "Waste output (kg/kg)": 0.30
            },
            "Environmental":{
                "Climate change (GWP100)": 0.30,
                "Acidification (AE)": 0.10,
                "Eutrophication Freshwater (P)": 0.10,
                "Particulate Matter (human health)": 0.10,
                "LandUse (soil quality index)": 0.10,
                "WaterUse (m³ world eq deprived)": 0.20,
                "Ionising radiation (kBq U-235 eq)": 0.10
            },
            "Manufacturer":{
                "Operator": 1.0
            }
        }

        # ============================================================
        # PROMETHEE SETTINGS
        # ============================================================

        thresholds = {
            "Ni concentration (%)": (0.0, 2.0),
            "Li concentration (%)": (0.0, 0.01),
            "Mg concentration (%)": (0.0, 0.05),
            "Ti concentration (%)": (0.0, 0.05),
            "Cu concentration (%)": (0.0, 1.0),
            "Operator": (0.0, 1.0),
            "Recycled input (kg/kg)": (0.0, 0.10),
            "Waste output (kg/kg)": (0.0, 0.05),
            "Climate change (GWP100)": (0.0, 5.0),
            "Acidification (AE)": (0.0, 0.05),
            "Eutrophication Freshwater (P)": (0.0, 0.003),
            "Particulate Matter (human health)": (0.0, 0.0000005),
            "LandUse (soil quality index)": (0.0, 20.0),
            "WaterUse (m³ world eq deprived)": (0.0, 3.0),
            "Ionising radiation (kBq U-235 eq)": (0.0, 0.2),
        }

        # Veto thresholds: if alternative a is worse than b by more than v,
        # then S(a,b) is penalized.
        veto_thresholds = {
            "Climate change (GWP100)": 8.0,
            "WaterUse (m³ world eq deprived)": 5.0,
            "Ni concentration (%)": 5.0,
            "Cu concentration (%)": 2.0,
        }

        # ============================================================
        # GROUP-LEVEL WEIGHT UNCERTAINTY
        # ============================================================
        """
        Group-level weights represent the relative importance of the
        main dimensions of the decision problem:
        - CRM
        - Circularity
        - Environmental
        - Manufacturer

        These weights are denoted as:
            W_g
        and must satisfy:
            W_g >= 0
            sum_g W_g = 1

        In the "bounded" sampling mode, lower and upper bounds are
        imposed on each group weight.
        In the "ordered" sampling mode, ordinal constraints are imposed.
        These can also include preference intensities.
        """
        # ============================================================

        group_bounds = {
            "CRM": (0.10,0.40),
            "Circularity": (0.10,0.40),
            "Environmental": (0.20,0.60),
            "Manufacturer": (0.05,0.25),
        }

        group_order_constraints = [
            ("Environmental", "Manufacturer", 1.5),
            ("CRM", "Manufacturer", 1.2),
            ("Circularity", "Manufacturer", 1.0),
        ]

        # ============================================================
        # LOCAL CRITERION-LEVEL WEIGHT UNCERTAINTY
        # ============================================================
        """
        Local weights represent the importance of criteria within
        each group.

        For a criterion j belonging to group g, the local weight is:
            w_{j|g}
        and must satisfy, within each group:
            w_{j|g} >= 0
            sum_{j in G_g} w_{j|g} = 1

        In the hierarchical model, the final global criterion weight is:
            w_j = W_g × w_{j|g}

        where:
            W_g       = sampled group weight
            w_{j|g}   = sampled local weight of criterion j within group g

        In the "bounded" sampling mode, local lower and upper bounds
        are imposed.
        In the "ordered" sampling mode, local ordinal constraints and
        preference intensities are imposed.

        A local ordinal constraint can be specified as:
        ("A", "B")
        meaning:
            w_A >= w_B
        or as:
        ("A", "B", intensity)
        meaning:
            w_A >= intensity × w_B
        """

        local_bounds = {
            "CRM": {
                "Ni concentration (%)": (0.10,0.40),
                "Li concentration (%)": (0.05,0.30),
                "Mg concentration (%)": (0.05,0.25),
                "Ti concentration (%)": (0.05,0.25),
                "Cu concentration (%)": (0.10,0.40),
            },
            "Circularity": {
                "Recycled input (kg/kg)": (0.40,0.80),
                "Waste output (kg/kg)": (0.20,0.60),
            },
            "Environmental": {
                "Climate change (GWP100)": (0.15,0.35),
                "Acidification (AE)": (0.05,0.20),
                "Eutrophication Freshwater (P)": (0.05,0.20),
                "Particulate Matter (human health)": (0.05,0.20),
                "LandUse (soil quality index)": (0.05,0.20),
                "WaterUse (m³ world eq deprived)": (0.10,0.30),
                "Ionising radiation (kBq U-235 eq)": (0.05,0.20),
            },
            "Manufacturer": {
                "Operator": (1.00,1.00),
            }
        }

        local_order_constraints = {
            "CRM": [
                ("Ni concentration (%)", "Li concentration (%)"),
                ("Ni concentration (%)", "Mg concentration (%)"),
                ("Cu concentration (%)", "Mg concentration (%)"),
                ("Cu concentration (%)", "Ti concentration (%)"),
            ],
            "Circularity": [
                ("Recycled input (kg/kg)", "Waste output (kg/kg)"),
            ],
            "Environmental": [
                ("Climate change (GWP100)", "Acidification (AE)"),
                ("Climate change (GWP100)", "Eutrophication Freshwater (P)"),
                ("Climate change (GWP100)", "Particulate Matter (human health)"),
                ("Climate change (GWP100)", "LandUse (soil quality index)"),
                ("Climate change (GWP100)", "Ionising radiation (kBq U-235 eq)"),
                ("WaterUse (m³ world eq deprived)", "Ionising radiation (kBq U-235 eq)"),
            ],
            "Manufacturer": []
        }

        criterion_bounds = {
            "Ni concentration (%)": (0.0,0.20),
            "Li concentration (%)": (0.0,0.15),
            "Mg concentration (%)": (0.0,0.12),
            "Ti concentration (%)": (0.0,0.12),
            "Cu concentration (%)": (0.0,0.20),
            "Recycled input (kg/kg)": (0.1,0.40),
            "Waste output (kg/kg)": (0.0,0.30),
            "Climate change (GWP100)": (0.1,0.25),
            "Acidification (AE)": (0.05,0.20),
            "Eutrophication Freshwater (P)": (0.05,0.20),
            "Particulate Matter (human health)": (0.05,0.20),
            "LandUse (soil quality index)": (0.05,0.20),
            "WaterUse (m³ world eq deprived)": (0.0,0.30),
            "Ionising radiation (kBq U-235 eq)": (0.05,0.20),
            "Operator": (0.05,0.25),
        }

        group_bounds = uncertain_mapping(group_bounds)
        local_bounds = {
            group: uncertain_mapping(bounds)
            for group, bounds in local_bounds.items()
        }
        criterion_bounds = uncertain_mapping(criterion_bounds)
        thresholds = uncertain_mapping(thresholds)

        constraints = WeightConstraints(
            group_bounds, local_bounds, criterion_bounds,
            group_order_constraints, local_order_constraints,
        )

        # ============================================================
        # COMPOSING ALMOST ALL COMBINATIONS OF PARAMETERS
        # ============================================================

        # "scenario", "method", "weight", "veto"
        test_cases = [
            ["deterministic", "promethee", "flat", "no"],
            ["deterministic", "promethee", "flat", "soft"],
            ["deterministic", "promethee", "flat", "hard"],
            ["deterministic", "promethee", "group", "no"],
            ["deterministic", "promethee", "hierarchical", "no"],
            ["random", "promethee", "flat", "no"],
            ["random", "promethee", "group", "no"],
            ["random", "promethee", "hierarchical", "no"],
            ["bounded", "promethee", "group", "no"],
            ["bounded", "promethee", "hierarchical", "no"],
            ["ordered", "promethee", "group", "no"],
            ["ordered", "promethee", "hierarchical", "no"],
            ["deterministic", "promethee_like", "group", "no"],
            ["deterministic", "promethee_like", "hierarchical", "no"],
        ]
        for settings in test_cases:
            logger.debug(f"Testing case: {settings}")
            config = McdaConfig(
                df=df,
                directions=directions,
                scenario=settings[0],
                method=settings[1],
                weight_mode=settings[2],
                groups=groups,
                thresholds=thresholds,
                veto_type=settings[3],
                veto_thresholds=veto_thresholds,
                n_samples=10,
                constraints=constraints,
            )
            results, plots, title = mcda(config)
            plt.close()  # Close plots to clear memory
        assert set(results.keys()) == {"net_flow_scores", "pairwise_prefs", "decision_matrix"}
        assert set(plots.keys()) == {"Net Flow Score", "Pairwise Preference Matrix"}
        assert title == "deterministic"
        return


class Explanations():
    # ============================================================
    # ANALYSIS SCENARIO SELECTION
    # ============================================================
    """
    The variable `scenario` controls what weights and constraints are used:
    deterministic:
        Fixed weights
    random:
        No bounds and no ordinal constraints are imposed.
    bounded:
        Lower and upper bounds are imposed, but no ordinal
        constraints are imposed.
    ordered:
        Ordinal constraints and preference intensities are imposed,
        but specific lower/upper bounds are not imposed.
    bounded_ordered:
        Lower/upper bounds and ordinal/intensity constraints are
        imposed simultaneously.

    If `scenario` is not deterministic, uncertain weights are 
    sampled through SMAA during weight sampling.
    ------------------------------------------------------------

    The uncertainty on the performances is not selected manually.
    It is detected automatically by checking whether the decision
    matrix contains interval values, represented as UncertainValue
    instances with lower and upper bounds.

    Therefore, the final analysis type is determined by combining:
    - scenario
    - presence/absence of uncertain performances in df

    This generates four analysis_type cases:
    1. deterministic: Fixed weights + deterministic performance values
    2. performance_uncertainty: Fixed weights + uncertain performance values
    3. smaa_weights: Uncertain weights + deterministic performance values
    4. full_smaa: Uncertain weights + uncertain performance values
    """

    scenario = "bounded"

    # ============================================================
    # DETERMINISTIC WEIGHT MODE
    # ============================================================
    """
    This parameter is used only when the analysis relies on fixed
    criterion weights, namely in:
    - deterministic
    - performance_uncertainty

    Available options:
    "flat": All final criteria receive the same weight.
    "group": Group weights are fixed, and each group weight is distributed
            equally among the criteria belonging to that group.
    "hierarchical": Final criterion weights are obtained as:
                    final weight = group weight × local criterion weight
        This allows criteria within a group to have different relative importance.
    """

    weight_mode = "flat"

    # ============================================================
    # METHOD SELECTION
    # ============================================================
    """
    method = "promethee_like"

    If q = 0: Type I / usual criterion
    If q > 0: Type II / U-shape criterion

    In both cases, preference is binary:
        P(a,b) = 1 if d(a,b) > q
               = 0 otherwise

    method = "promethee"

    If q = 0 and p > 0: Type III / V-shape criterion
    If q > 0 and p > q: Type V / linear preference with indifference area
    """

    method = "promethee_like"

    # ============================================================
    # VETO SETTINGS
    # ============================================================

    use_veto = False

    # Type of veto:
    # "hard" => set S(a,b) to 0
    # "soft" => multiply S(a,b) by a penalty factor
    veto_type = "soft"

    penalty_factor = 0.5


    # ============================================================
    # WEIGHT UNCERTAINTY MODEL
    # ============================================================
    """
    This section defines how criterion weights are generated in
    the SMAA analysis.

    The model supports three alternative weighting structures:

    1) flat
        Final criterion weights are sampled directly.
        No group structure is imposed.
            w = (w_1, ..., w_m)
            sum_j w_j = 1

    2) group
        Only group-level weights are sampled.
        Each sampled group weight is then uniformly distributed
        among the criteria belonging to that group.
            w_j = W_g / |G_g|
    where criterion j belongs to group g.

    3) hierarchical
    Both group-level weights and local within-group weights
    are sampled.
        w_j = W_g × w_{j|g}
    This allows criteria in the same group to have different
    local importance.
    """

    weight_mode = "flat"


class ActiveConstraintsTests(TestCase):
    """get_active_constraints fills every level, for every scenario."""
    def config(self, scenario, weight_mode="flat", constraints=None):
        return McdaConfig(
            df=pd.DataFrame({"a": [1.0, 2.0], "b": [2.0, 1.0], "c": [1.0, 1.0]}, index=["x", "y"]),
            directions={"a": "max", "b": "min", "c": "max"},
            scenario=scenario, method="simple", criteria=["a", "b", "c"],
            weight_mode=weight_mode, groups={"g1": ["a", "b"], "g2": ["c"]},
            constraints=constraints,
        )

    def test_every_scenario_sets_criterion_bounds(self):
        from ..mcda import get_active_constraints
        for scenario in ("random", "bounded", "ordered", "bounded_ordered"):
            active = get_active_constraints(self.config(scenario, constraints=WeightConstraints()))
            self.assertEqual(set(active.criterion), {"a", "b", "c"}, scenario)
            self.assertEqual(set(active.group), {"g1", "g2"}, scenario)

    def test_ordered_equal_mode_samples_weights(self):
        """The case from the wizard: scenario 'ordered', weight mode 'equal'."""
        from ..mcda import sample_smaa_weights
        config = self.config("ordered", "equal", WeightConstraints(criterion_order=[]))
        sample_smaa_weights(config)
        self.assertAlmostEqual(sum(config._weights.values()), 1.0)

    def test_flat_mode_uses_criterion_ranking(self):
        from ..mcda import sample_smaa_weights
        config = self.config("ordered", "flat", WeightConstraints(criterion_order=[("c", "a"), ("a", "b")]))
        for _ in range(20):
            sample_smaa_weights(config)
            w = config._weights
            self.assertGreaterEqual(w["c"], w["a"])
            self.assertGreaterEqual(w["a"], w["b"])

    def test_bounded_keeps_user_bounds_and_does_not_change_config(self):
        from ..mcda import get_active_constraints
        given = WeightConstraints(
            criterion={"a": UncertainValue(0.5, 0.6)},
            criterion_order=[("a", "b")],
        )
        active = get_active_constraints(self.config("bounded", constraints=given))
        self.assertEqual(
            active.criterion,
            {"a": UncertainValue(0.5, 0.6), "b": UncertainValue(0.0, 1.0), "c": UncertainValue(0.0, 1.0)},
        )
        self.assertEqual(active.criterion_order, [])     # bounded: no ordering
        self.assertEqual(given.criterion_order, [("a", "b")])  # user settings unchanged
