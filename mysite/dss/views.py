import pandas as pd

from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.generic import DetailView
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import generics, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.throttling import AnonRateThrottle
from rest_framework import serializers
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, inline_serializer

from .serializers import (
    ExperimentSerializer, ExperimentComparisonSerializer,
    WeldStationSerializer, WeldingSetupSerializer,
    WeldingSetupComparisonSerializer,
    McdaRequestSerializer, SupplyChainRequestSerializer,
)
from .mcda import McdaConfig, WeightConstraints, mcda, ranking_to_pairwise
from .models import (
    McdaSession, DecisionMatrix, Criterion, CritGroup, Results, ResultPlot, WeldingSetup,
)
from .ui_views import ROLES, matrix_rows, steps
from .kpi_calc import (
    RESULT_NAMES,
    lookup, qual_to_val, PD_STATION_DEFAULTS, pd_kpi_input,
    create_criteria, calculate_experiment_kpis, calculate_kpis,
)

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

SESSION_ID_RESPONSE = inline_serializer("McdaSessionId", {"session_id": serializers.UUIDField()})


@extend_schema(tags=["Decision support"], request=ExperimentSerializer(many=True),
               responses={201: SESSION_ID_RESPONSE})
class ExperimentComparisonInitView(OpenApiView):
    """Receives an experiment list, returns an MCDA session ID."""
    def post(self, request):
        serializer = ExperimentComparisonSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        session = calculate_kpis(
            [pd_kpi_input(exp) for exp in serializer.validated_data]
        )
        return Response({"session_id": str(session.token)}, status=status.HTTP_201_CREATED)

@extend_schema(tags=["Decision support"], request=WeldingSetupSerializer(many=True),
               responses={201: SESSION_ID_RESPONSE})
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


class McdaResultsView(DetailView):
    """View figures and tables of MCDA results.
    For UI sessions also: PD recommends experiments, KAM creates DPPs."""
    model = Results
    template_name = "dss/results.html"
    context_object_name = 'result'

    def get_object(self, queryset=None):
        result = get_object_or_404(
            Results, session__token=self.kwargs["token"],
            computed_at__gte=timezone.now() - Results.LIFETIME,
        )
        check_session_access(self.request, result.session)
        return result

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        result = self.object
        session = result.session
        context.update({
            "session": session,
            "title": result.title + " MCDA results",
            "plot_names": list(result.plot_set.values_list("name", flat=True)),
            "sections": result.sections,
        })
        context.update(ui_session_context(session, "results"))
        if session.user_id:
            context["alternatives"] = session.alternatives.select_related(
                "experiment", "production_line").order_by("pk")
            # The performance matrix in the layout of step 3
            context["rows"] = matrix_rows(session)
        return context


def plot_view(request, token, plot_name: str) -> HttpResponse:
    """Plots a single figure (embedded in another page)"""
    plot = ResultPlot.objects.filter(
        results__session__token=token, name=plot_name,
        results__computed_at__gte=timezone.now() - Results.LIFETIME,
    ).only("svg").first()
    if plot is None:
        return HttpResponse(
            "Plot not found or results expired.",
            status=404,
            content_type="text/plain",
        )
    return HttpResponse(plot.svg, content_type="image/svg+xml")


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
