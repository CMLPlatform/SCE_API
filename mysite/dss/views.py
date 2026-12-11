import pandas as pd

from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render, reverse
from django.views.generic import DetailView
from rest_framework.views import APIView, View
from rest_framework.response import Response
from rest_framework import generics, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.throttling import AnonRateThrottle
from rest_framework import serializers
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiResponse, extend_schema, inline_serializer

from .serializers import (
    ExperimentSerializer, ExperimentComparisonSerializer,
    WeldStationSerializer, WeldingSetupSerializer,
    WeldingSetupComparisonSerializer,
    McdaRequestSerializer, SupplyChainRequestSerializer,
)
from .mcda import McdaConfig, WeightConstraints, mcda, ranking_to_pairwise
from .models import (
    McdaSession, DecisionMatrix, Criterion, CritGroup, Results, WeldingSetup,
)
from .forms import (
    KpiSelectionForm, BaseConfigForm, WeightsThresholdsForm, SamplingConfigForm,
    used_group_names,
)
from .plot import fig_to_bytes
from .ui_views import ROLES, steps
from .kpi_calc import (
    PLOT_TIMEOUT, RESULT_NAMES, _build_sections,
    lookup, qual_to_val, PD_STATION_DEFAULTS, pd_kpi_input,
    create_criteria, calculate_experiment_kpis, calculate_kpis,
)

# -----------------------------------
# Context definitions for forms
# -----------------------------------

def step1_context() -> dict:
    """
    Static context for step 1 form.
    Each option dict: {value, label, hint}.
    Hints help users who aren't MCDA experts.
    """
    return {
        "scenario_options": [
            {"value": "deterministic", "label": "Deterministic",
             "hint": "Criteria have a fixed importance (weight)."},
            {"value": "random",  "label": "Random",
            "hint": "Uncertain importance, without bounds or constraints."},
            {"value": "bounded", "label": "Bounded",
            "hint": "The importance of each criterion is within a range."},
            {"value": "ordered", "label": "Ordered",
            "hint": "The criteria can be ordered by level of importance."},
            {"value": "bounded_ordered", "label": "Bounded ordered",
            "hint": "Both lower and upper bounds, and an importance order apply."},
        ],
        "method_options": [
            {"value": "simple", "label": "Simple",
             "hint": "Define the importance of criteria."},
            {"value": "promethee_like", "label": "Intermediate",
             "hint": "Also define indifference thresholds."},
            {"value": "promethee", "label": "Advanced",
             "hint": "Also define indifference and preference thresholds."},
        ],
        "weight_mode_options": [
            {"value": "equal", "label": "Equal",
             "hint": "All criteria have the same weight."},
            {"value": "flat", "label": "Flat",
             "hint": "One weight per criterion."},
            {"value": "group", "label": "Group",
             "hint": "Criteria are grouped; weights are equal within a group."},
            {"value": "hierarchical", "label": "Hierarchical",
             "hint": "Group weights × local criterion weights."},
        ],
        "veto_type_options": [
            {"value": "no",   "label": "None",  "hint": "No veto applied"},
            {"value": "hard", "label": "Hard",  "hint": "Disqualify alternatives"},
            {"value": "soft", "label": "Soft",  "hint": "Penalise alternatives"},
        ],
    }

def step2_context(session) -> dict:
    """
    Dynamic context for step 2 — depends on session choices.
    """
    directions = {crit.name: crit.direction for crit in session.criteria}
    group_names = used_group_names(session)
    criteria_by_group = {
        group: list(session.criteria.filter(group__name=group).values_list("name", flat=True))
        for group in group_names
    }

    threshold_hint = (
        "PROMETHEE requires an indifference and preference threshold per criterion "
        "(leave empty or enter a range: q, p)."
        if session.method == "promethee"
        else "Enter the threshold value for each criterion. (Optional)"
    )

    return {
        "criteria": directions,
        "groups": group_names,
        "criteria_by_group": criteria_by_group,
        "threshold_hint": threshold_hint,
        "weight_range": session.scenario.startswith("bounded"),
    }

def step3_context(session) -> dict:
    """
    Dynamic context for step 3:
    - All active criteria and groups
    - Criteria in each group (dict)
    """
    criteria = session.criteria
    groups   = {crit.group for crit in criteria}

    if session.weight_mode == "hierarchical":
        criteria_by_group = {
            group.name: [c.name for c in group.criteria.filter(used=True)]
            for group in groups
        }
    else:
        criteria_by_group = {}
 
    return {
        "groups":            list(groups),
        "criteria":          list(criteria),
        "criteria_by_group": criteria_by_group,
    }

# -----------------------------------
# The actual views
# -----------------------------------

class OpenApiView(APIView):
    """DSS API endpoints stay usable without login, so partner tools can
    call them. Anonymous callers are rate-limited (see settings)."""
    permission_classes = [AllowAny]
    throttle_classes = [AnonRateThrottle]

@extend_schema(tags=["Decision support"])
class ExperimentCreateView(OpenApiView, generics.CreateAPIView):
    """Stores an experiment, returns it including its ID."""
    serializer_class = ExperimentSerializer

@extend_schema(tags=["Decision support"])
class WeldStationCreateView(OpenApiView, generics.CreateAPIView):
    """Stores a weld station, returns it including its ID."""
    serializer_class = WeldStationSerializer

@extend_schema(tags=["Decision support"], request=ExperimentSerializer, responses={200: OpenApiTypes.OBJECT})
class ExperimentKpiView(OpenApiView):
    """Receives an experiment, returns a KPI set."""
    def post(self, request):
        serializer = ExperimentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        data = pd_kpi_input(serializer.validated_data)
        kpi_dict = calculate_experiment_kpis(data, "pd")
        return Response(kpi_dict, status=status.HTTP_200_OK)

@extend_schema(tags=["Decision support"], request=WeldingSetupSerializer,
               responses={201: OpenApiTypes.OBJECT})
class WeldingSetupKpiView(OpenApiView):
    """Receives an experiment ID, weld station ID, and setup parameters.
    Stores the combination, returns its KPI set and supply chain ID."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from .lca import build_supply_chain  # Import here: loads Brightway (slow)

        serializer = WeldingSetupSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        setup = serializer.save()
        data = setup.as_kpi_input()

        results = {
            "setup_id": setup.pk,
            "kpis": calculate_experiment_kpis(data, "kam"),
            "chain_id": build_supply_chain(data, request.user).pk,
        }
        return Response(results, status=status.HTTP_201_CREATED)

@extend_schema(tags=["Decision support"], request=ExperimentSerializer(many=True),
               responses={302: OpenApiResponse(description="Redirect to the MCDA wizard.")})
class ExperimentComparisonInitView(OpenApiView):
    """Receives an experiment list, redirects to MCDA wizard."""
    def post(self, request):
        serializer = ExperimentComparisonSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        session = calculate_kpis(
            [pd_kpi_input(exp) for exp in serializer.validated_data]
        )

        return redirect(
            reverse("wizard", kwargs={"token": session.token, "step": 1})
        )

@extend_schema(tags=["Decision support"], request=WeldingSetupSerializer(many=True), responses={201: inline_serializer("McdaSessionId", {"session_id": serializers.UUIDField()})})
class KamComparisonInitView(OpenApiView):
    """Receives a list of (experiment ID, weld station ID) pairs,
    returns an MCDA session ID. The pairs are not stored."""
    def post(self, request):
        serializer = WeldingSetupComparisonSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        valid_data = [
            WeldingSetup(**item).as_kpi_input()
            for item in serializer.validated_data
        ]
        session = calculate_kpis(valid_data, role="kam")

        return Response({"session_id": str(session.token)}, status=status.HTTP_201_CREATED)

def check_session_access(request, session: McdaSession) -> None:
    """Sessions made in the UI belong to their user; API sessions (no user)
    are open to anyone with the token."""
    if session.user_id is None:
        return
    if not request.user.is_authenticated:
        raise PermissionDenied
    if session.user_id != request.user.id and not request.user.is_staff:
        raise Http404("No such decision session.")


def ui_session_context(session: McdaSession, current: str) -> dict:
    """Stepper of the UI workflow, for sessions made in the UI."""
    if session.user_id is None:
        return {}
    return {"ui_steps": steps(session, session.role, current),
            "role_name": ROLES.get(session.role, "")}


class McdaWizardView(View):
    """View multiple forms, guiding the user in seting up MCDA configuration.

    Steps: 1 KPI selection (sessions from the API only; the UI has its own
    criteria and missing-values steps), 2 analysis setup, 3 weights and
    thresholds, 4 sampling and ranking (uncertain scenarios only).
    """
    FIRST_STEP = 1
    LAST_STEP = 4

    def _next_step(self, current_step: int, session: McdaSession) -> int | None:
        """Decision tree: select the next form"""
        if current_step < 3:  # Forms 1 and 2 are always shown
            return current_step + 1
        if current_step == 3:
            # Sampling is needed for uncertain weights or uncertain values
            if session.scenario != "deterministic" or session.has_uncertain_values():
                return 4
            return None  # deterministic: skip Form 4
        return None  # step 4 is always the last
    
    def get_form(self, step: int, session: McdaSession, data=None):
        """Returns the right form for the current step."""
        if step == 1:
            return KpiSelectionForm(session, data)
        elif step == 2:
            return BaseConfigForm(data)
        elif step == 3:
            return WeightsThresholdsForm(session, data)
        elif step == 4:
            return SamplingConfigForm(session, data)

    def get_context(self, step: int, session: McdaSession, **kwargs):
        if step == 1:
            context = {"groups": kwargs["form"].groups}
        elif step == 2:
            context = step1_context()
        elif step == 3:
            context = step2_context(session)
        elif step == 4:
            context = step3_context(session)
        context.update(kwargs)
        context["session"] = session
        context.update(ui_session_context(session, "mcda"))
        if context.get("ui_steps") and step == 2:
            # UI sessions come from the performance matrix
            context["back_url"] = reverse("dss_ui:matrix", kwargs={"token": session.token})
        return context

    def _check(self, request, token, step: int):
        """The session, or a response to return instead."""
        if not self.FIRST_STEP <= step <= self.LAST_STEP:
            raise Http404("No such step.")
        session = get_object_or_404(McdaSession, token=token)
        check_session_access(request, session)
        if session.user_id is not None:
            if step == 1:  # The UI selects criteria in its own steps
                return session, redirect("dss_ui:criteria", token=token)
            if session.status not in (McdaSession.Status.CALCULATED, McdaSession.Status.COMPLETE):
                return session, redirect("dss_ui:calculate", token=token)
        return session, None

    def get(self, request, token, step: int):
        session, response = self._check(request, token, step)
        if response:
            return response
        form = self.get_form(step, session)
        context = self.get_context(step, session=session, form=form)
        return render(request, f"dss/step_{step}.html", context)

    def post(self, request, token, step: int):
        session, response = self._check(request, token, step)
        if response:
            return response
        form = self.get_form(step, session, data=request.POST)

        if not form.is_valid():
            context = self.get_context(step, session, form=form)
            return render(request, f"dss/step_{step}.html", context)

        form.save(session)

        next_step = self._next_step(step, session)
        if next_step:
            return redirect("wizard", token=token, step=next_step)

        # All steps done. Run the MCDA calculations
        config = session.build_config()
        try:
            results, plots, title = mcda(config)
        except RuntimeError as e:
            return render(request, "dss/error.html", {"error": e})

        # Cache the created figures
        for name, fig in plots.items():
            cache.set(
                f"mcda_plot_{token}_{name}",
                fig_to_bytes(fig),
                timeout=PLOT_TIMEOUT,
            )
        # Redirect to the results page with plots
        result, _ = Results.objects.update_or_create(
            session=session,
            defaults={
                'title': title.replace('_', ' ').title().replace("maa", "MAA"),
                'plots': list(plots.keys()),
                'sections': _build_sections(results),
            }
        )
        session.status = McdaSession.Status.COMPLETE
        session.save(update_fields=["status"])
        return redirect('results', token=token)


class McdaResultsView(DetailView):
    """View figures and tables of MCDA results.
    For UI sessions also: PD recommends experiments, KAM creates DPPs."""
    model = Results
    template_name = "dss/results.html"
    context_object_name = 'result'

    def get_object(self, queryset=None):
        result = get_object_or_404(Results, session__token=self.kwargs["token"])
        check_session_access(self.request, result.session)
        return result

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        result = self.object
        session = result.session
        context.update({
            "session": session,
            "title": result.title + " MCDA results",
            "plot_names": result.plots,
            "sections": result.sections,
            # The first settings step: criteria selection for API sessions
            "settings_step": 2 if session.user_id else 1,
        })
        context.update(ui_session_context(session, "results"))
        if session.user_id:
            context["alternatives"] = session.alternatives.select_related(
                "experiment", "production_line").order_by("pk")
        return context


def plot_view(request, token, plot_name: str) -> HttpResponse:
    """Plots a single figure (embedded in another page)"""
    fig_bytes = cache.get(f"mcda_plot_{token}_{plot_name}")
    if fig_bytes is None:
        return HttpResponse(
            "Plot not found or session expired.",
            status=404,
            content_type="text/plain",
        )
    return HttpResponse(fig_bytes, content_type="image/svg+xml")


@extend_schema(tags=["Decision support"], request=McdaRequestSerializer, responses={200: OpenApiTypes.OBJECT})
class McdaCalculationView(OpenApiView):
    """
    Receives: decision matrix & MCDA setttings.
    Returns: ranking and score of alternatives.
    """
    DEFAULT_GROUPS = {
        "Technical quality": {"Porosity", "Tensile strength", "Weld depth"},
        "Economic": {
            "Operating costs",
            "Total production costs",
            "Maintenance costs",
        },
        "Sustainability": {
            "Process energy use",
            "Process carbon footprint",
            "Product carbon footprint",
        },
        "Circularity": {"Scrap rate", "Recyclability"},
        "Productivity": {
            "Production cycle time",
            "Process automation level",
            "Operator specialisation level",
            "Process monitoring",
            "Production lead time",
            "Machine saturation",
        },
    }

    def serialize_results(self, data: dict):
        if "net_flow_scores" in data:
            df = data["net_flow_scores"][["NFS (phi)", "rank"]]
        else:
            df = pd.concat(
                [data["mean_net_flows"], data["expected_rank"]], axis=1
            )

        df.columns = ["score", "rank"]
        return df.to_dict('index')

    def post(self, request):
        request_serializer = McdaRequestSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)
        data = request_serializer.validated_data

        try:  # Convert decision matrix to a DataFrame
            decision_matrix = pd.DataFrame.from_dict(
                data["decision_matrix"], orient='index'
            )
        except BaseException as e:
            return Response({"Issue with decision matrix": str(e)},
                            status=status.HTTP_400_BAD_REQUEST)

        try:  # Compile a config object, run MCDA
            groups = data.get("groups", self.DEFAULT_GROUPS)
            constraints = WeightConstraints(
                group=data.get("group_weights"),
                local=data.get("local_weights"),
                criterion=data.get("crit_weights"),
                group_order=ranking_to_pairwise(data.get("group_ranks")),
                criterion_order=ranking_to_pairwise(data.get("crit_ranks")),
            )
            if local_ranks := data.get("local_ranks"):
                constraints.local_order = {
                    g: ranking_to_pairwise(local_ranks[g])
                    if g in local_ranks else []
                    for g in groups
                }

            config = McdaConfig(
                df              = decision_matrix,
                directions      = data["directions"],
                scenario        = data["scenario"],
                method          = data["method"],
                weight_mode     = data["weight_mode"],
                groups          = groups,
                thresholds      = data.get("thresholds"),
                # Veto settings
                veto_type       = data.get("veto_type", "no"),
                veto_thresholds = data.get("veto_thresholds"),
                penalty_factor  = data.get("penalty_factor", 0.5),
                # Sampling
                n_samples       = data.get("n_samples", 10000),
                alpha           = data.get("alpha", 1.0),
                alpha_group     = data.get("alpha_group", 1.0),
                alpha_local     = data.get("alpha_local", 1.0),
                # Weights & constraints
                constraints     = constraints,
            )
            result = mcda(config)[0]
        except ValueError as e:
            return Response({"Error": e}, status=status.HTTP_400_BAD_REQUEST)

        return Response(self.serialize_results(result), status=status.HTTP_200_OK)


@extend_schema(tags=["Decision support"], request=SupplyChainRequestSerializer,
               responses={201: inline_serializer("SupplyChainCreated", {"chain_id": serializers.IntegerField()})})
class SupplyChainCreateView(APIView):
    """Receives process names and parameters, returns a supply chain ID"""
    def post(self, request):
        from .lca import build_supply_chain  # Import here: loads Brightway (slow)

        serializer = SupplyChainRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data  # contains UncertainValue objects

        line = build_supply_chain(data, request.user)
        return Response({"chain_id": line.pk}, status=status.HTTP_201_CREATED)
