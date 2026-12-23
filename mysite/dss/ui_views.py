"""UI-driven DSS workflow for process developers (PD) and key account
managers (KAM). The API views in views.py stay available.

PD:  welcome → 1 experiments → 3 calculation and performance matrix (with
     the missing values) → 4 MCDA preferences (McdaSettings) → 5 results.
     Step 1 selects the default criteria; step 2 (criteria) is optional.
KAM: welcome → 1 setups → 2-5 as PD → 6 DPP metadata.

All state lives on McdaSession (found by its token); each UI session belongs
to the user who made it. The current role is kept in the browser session.
"""
from collections import defaultdict

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View
from django.views.generic import CreateView, ListView, TemplateView

from .catalogue import (
    direction, entries_by_key, is_computable, is_yes_no, load_catalogue, missing_cells, unfilled_cells,
)
from .forms import (
    BaseConfigForm, MissingValuesForm, SamplingConfigForm, ThresholdSlidersForm, WeightsThresholdsForm,
    used_group_names,
)
from .kpi_calc import _build_sections, format_number
from .mcda import mcda
from .models import (
    CritGroup, Criterion, DecisionMatrix, DppDefaults, Experiment, McdaDefaults, McdaSession, ResultPlot, Results,
    WeldingSetup, WeldStation,
)
from .plot import fig_to_bytes
from .tasks import is_stalled, start_calculation
from .thresholds import (
    BINARY, QUALITATIVE, criterion_kind, ensure_thresholds, slider_step, spread, thresholds_of,
)
from .ui_forms import (
    DetailsForm, PropertiesForm, PublisherForm, SetupFormSet, StationCreateForm, StationForm,
    defaults_for,
)

ROLES = dict(McdaSession.Role.choices)
# Criteria selected when a session's criteria are chosen for the first time
# (step 1; the catalogue's quality and productivity parameters are added)
DEFAULT_CRITERIA = {
    "pd": ["kpi:Process energy use", "kpi:Process carbon footprint", "kpi:Operating costs"],
    "kam": ["kpi:Process energy use", "kpi:Process carbon footprint", "kpi:Total production costs",
            "kpi:Maintenance costs", "kpi:Production cycle time", "kpi:Product carbon footprint",
            "kpi:Scrap rate", "kpi:Recyclability"],
}
# The matrix is calculated; with results (COMPLETE) and a decision (DECIDED)
DONE = (McdaSession.Status.CALCULATED, McdaSession.Status.COMPLETE, McdaSession.Status.DECIDED)
HAS_RESULTS = (McdaSession.Status.COMPLETE, McdaSession.Status.DECIDED)


def get_user_session(request, token) -> McdaSession:
    """The UI session with `token`, if it belongs to the user (or staff). Else 404."""
    session = get_object_or_404(McdaSession, token=token)
    if session.user_id != request.user.id and not request.user.is_staff:
        raise Http404("No such decision session.")
    return session


def steps(session: McdaSession | None, role: str, current: str) -> list[dict]:
    """The stepper of the workflow: label, link (when reachable) and state."""
    def url(name, **kwargs):
        return reverse(f"dss_ui:{name}", kwargs=kwargs)

    token = session.token if session else None
    calculated = session is not None and session.status in DONE
    complete = calculated and not unfilled_cells(session)
    if role == "kam":
        first = [("select", "1. Setups", url("kam_edit", token=token) if token else url("kam_setups"))]
    else:
        first = [("select", "1. Experiments", url("pd_edit", token=token) if token else url("pd_select"))]
    later = [
        ("criteria", "2. Criteria", url("criteria", token=token) if token else None),
        ("matrix", "3. Performance", url("matrix", token=token) if calculated else None),
        ("mcda", "4. Preferences", url("set-mcda", token=token, part=1) if complete else None),
        ("results", "5. Results",
         reverse("results", kwargs={"token": token}) if session is not None and hasattr(session, "results") else None),
    ]
    if role == "kam":
        later.append(("dpp", "6. DPP", None))
    return [{"key": key, "label": label, "url": link, "current": key == current}
            for key, label, link in first + later]


class UiContextMixin(LoginRequiredMixin):
    """The role comes from the decision session; pages shown before a session
    exists (step 1, the stations) belong to one role, set by `role`."""
    step_key = ""
    role = None

    def ui_context(self, session=None, **kwargs) -> dict:
        role = session.role if session else self.role
        return {
            "session": session, "role": role, "role_name": ROLES.get(role, ""),
            "ui_steps": steps(session, role, self.step_key) if role else [],
            **kwargs
        }


# -----------------------------------
# Welcome
# -----------------------------------

class WelcomeView(UiContextMixin, TemplateView):
    template_name = "dss/welcome.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["roles"] = ROLES
        context["sessions"] = McdaSession.objects.filter(
            user=self.request.user).order_by("-created_at")[:10]
        return context

    def post(self, request):
        """Delete a decision session. (A new decision starts with the links to
        PD or KAM step 1; that step creates the session, with its role.)"""
        if request.POST.get("action") == "delete":
            session = get_user_session(request, request.POST.get("token"))
            session.delete()
            messages.success(request, "The decision session was deleted.")
        return redirect("dss_ui:welcome")


# -----------------------------------
# PD 1: experiments
# -----------------------------------

def experiment_groups(experiments) -> list[dict]:
    """Experiments grouped by weld length and materials."""
    groups = defaultdict(list)
    for experiment in experiments:
        groups[experiment.group_key].append(experiment)
    return [
        {"index": i, "weld_length": key[0], "materials": ", ".join(key[1]) or "no materials",
         "experiments": members}
        for i, (key, members) in enumerate(sorted(groups.items(), key=lambda kv: (kv[0][0], kv[0][1])))
    ]


class ExperimentSelectView(UiContextMixin, View):
    step_key = "select"
    role = McdaSession.Role.PD
    template_name = "dss/experiment_select.html"

    def render_page(self, request, session, selected):
        groups = experiment_groups(Experiment.objects.order_by("experiment_id"))
        context = self.ui_context(session, groups=groups, selected=set(selected))
        return render(request, self.template_name, context)

    def get(self, request, token=None):
        session = get_user_session(request, token) if token else None
        selected = session.alternatives.values_list("experiment_id", flat=True) if session else []
        return self.render_page(request, session, selected)

    def post(self, request, token=None):
        session = get_user_session(request, token) if token else None
        ids = [int(pk) for pk in request.POST.getlist("experiments") if pk.isdigit()]
        experiments = list(Experiment.objects.filter(pk__in=ids))
        if len(experiments) < 2:
            messages.error(request, "Select at least two experiments to compare.")
            return self.render_page(request, session, ids)
        if len({e.group_key for e in experiments}) > 1:
            messages.warning(
                request, "The selected experiments differ in weld length or materials, "
                "so their results may not be comparable."
            )
        with transaction.atomic():
            if session is None:
                session = McdaSession.objects.create(user=request.user, role=self.role)
            session.alternatives.exclude(experiment__in=experiments).delete()
            existing = set(session.alternatives.values_list("experiment_id", flat=True))
            for experiment in experiments:
                if experiment.pk not in existing:
                    DecisionMatrix.objects.create(
                        session=session, name=str(experiment), experiment=experiment,
                    )
            mark_changed(session)
        return start_with_default_criteria(session)


def mark_changed(session) -> None:
    """Inputs changed: the matrix must be calculated again."""
    if session.status != McdaSession.Status.CALCULATING:
        session.status = McdaSession.Status.DRAFT
        session.save(update_fields=["status"])


def ensure_calculation(session) -> None:
    """Start the calculation, unless one is running."""
    if session.status != McdaSession.Status.CALCULATING or is_stalled(session):
        start_calculation(session)


def default_criteria_keys(session, alternatives) -> set[str]:
    """Catalogue keys selected by default: DEFAULT_CRITERIA of the role, and
    the quality and productivity parameters of the alternatives."""
    return set(DEFAULT_CRITERIA[session.role]) | {
        key for key in entries_by_key(session.role, alternatives)
        if key.startswith(("quality:", "productivity:"))
    }


def start_with_default_criteria(session):
    """After step 1: select the default criteria (unless the user chose
    criteria before) and calculate the performance matrix. Step 2 can
    change the criteria afterwards."""
    if not session.all_criteria.exists():
        alternatives = list(session.alternatives.select_related("experiment", "setup__station"))
        catalogue = entries_by_key(session.role, alternatives)
        keys = default_criteria_keys(session, alternatives)
        sync_criteria(session, [entry for key, entry in catalogue.items() if key in keys])
    ensure_calculation(session)
    return redirect("dss_ui:calculate", token=session.token)


# -----------------------------------
# Welding stations (a library page, linked from the sidebar)
# -----------------------------------

class StationListView(UiContextMixin, ListView):
    role = McdaSession.Role.KAM
    model = WeldStation
    template_name = "dss/station_list.html"
    ordering = ["name", "pk"]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        edit = self.request.GET.get("edit")
        for station in context["object_list"]:
            station.edit_form = StationForm(instance=station, prefix=f"st{station.pk}")
            station.editing = edit == str(station.pk)
        context.update(self.ui_context(None))
        return context


class StationCreateView(UiContextMixin, CreateView):
    """Add a welding station by hand. Returns to `?next=` (e.g. the setup
    builder) when that is a page of this site, else to the station list."""
    role = McdaSession.Role.KAM
    model = WeldStation
    form_class = StationCreateForm
    template_name = "dss/station_form.html"

    def next_url(self) -> str | None:
        url = self.request.POST.get("next") or self.request.GET.get("next")
        if url and url_has_allowed_host_and_scheme(
            url, allowed_hosts={self.request.get_host()}, require_https=self.request.is_secure()
        ):
            return url
        return None

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self.ui_context(None, verbose_name="welding station", next=self.next_url()))
        return context

    def get_success_url(self):
        return self.next_url() or f"{reverse('dss_ui:stations')}#station-{self.object.pk}"

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, f"Added welding station '{self.object}'.")
        return response


class StationDuplicateView(LoginRequiredMixin, View):
    def post(self, request, pk):
        station = get_object_or_404(WeldStation, pk=pk)
        name = station.name or str(station)
        station.pk = None
        station.id = None
        station.name = f"{name}-copy"[:100]
        station.save()
        messages.success(request, f"Copied to '{station.name}'. Change its name and location below.")
        return redirect(f"{reverse('dss_ui:stations')}?edit={station.pk}#station-{station.pk}")


class StationEditView(LoginRequiredMixin, View):
    def post(self, request, pk):
        station = get_object_or_404(WeldStation, pk=pk)
        form = StationForm(request.POST, instance=station, prefix=f"st{pk}")
        if form.is_valid():
            form.save()
            messages.success(request, f"Saved '{station}'.")
        else:
            messages.error(request, "Not saved: " + "; ".join(
                f"{field}: {', '.join(errors)}" for field, errors in form.errors.items()))
        return redirect(f"{reverse('dss_ui:stations')}#station-{pk}")


class StationDeleteView(LoginRequiredMixin, View):
    """Delete a station and, by cascade, its welding setups. Decision
    alternatives made from those setups keep their values."""
    def post(self, request, pk):
        station = get_object_or_404(WeldStation, pk=pk)
        name = str(station)
        n_setups = station.setups.count()
        station.delete()
        extra = f" and {n_setups} welding setup{'s' if n_setups != 1 else ''}" if n_setups else ""
        messages.success(request, f"Deleted welding station '{name}'{extra}.")
        return redirect("dss_ui:stations")


# -----------------------------------
# KAM 1: welding setups
# -----------------------------------

class SetupBuilderView(UiContextMixin, View):
    step_key = "select"
    role = McdaSession.Role.KAM
    template_name = "dss/setup_builder.html"

    def render_page(self, request, session, formset):
        return render(request, self.template_name, self.ui_context(session, formset=formset))

    def queryset(self, session):
        if session is None:
            return WeldingSetup.objects.none()
        return WeldingSetup.objects.filter(alternatives__session=session).order_by("pk")

    def get(self, request, token=None):
        session = get_user_session(request, token) if token else None
        queryset = self.queryset(session)
        formset = SetupFormSet(queryset=queryset)
        if not queryset.exists():
            formset = SetupFormSet(queryset=queryset, initial=[{}, {}])
            formset.extra = 2
        return self.render_page(request, session, formset)

    def post(self, request, token=None):
        session = get_user_session(request, token) if token else None
        formset = SetupFormSet(request.POST, queryset=self.queryset(session))
        if not formset.is_valid():
            return self.render_page(request, session, formset)
        with transaction.atomic():
            if session is None:
                session = McdaSession.objects.create(user=request.user, role=self.role)
            for form in formset.deleted_forms:
                if form.instance.pk:
                    session.alternatives.filter(setup=form.instance).delete()
            setups = formset.save()
            for setup in setups:
                alternative = session.alternatives.filter(setup=setup).first()
                name = str(setup)[:100]
                if alternative is None:
                    DecisionMatrix.objects.create(
                        session=session, name=name, setup=setup, experiment=setup.experiment,
                    )
                else:
                    alternative.name, alternative.experiment = name, setup.experiment
                    alternative.save(update_fields=["name", "experiment"])
            mark_changed(session)
        return start_with_default_criteria(session)


# -----------------------------------
# Step 2: criteria
# -----------------------------------

class CriteriaSelectView(UiContextMixin, View):
    step_key = "criteria"
    template_name = "dss/criteria_select.html"

    def get(self, request, token):
        session = get_user_session(request, token)
        selected = set(session.criteria.values_list("key", flat=True))
        if not session.all_criteria.exists():
            alternatives = list(session.alternatives.select_related("experiment", "setup__station"))
            selected = default_criteria_keys(session, alternatives)
        return self.render_page(request, session, selected)

    def render_page(self, request, session, selected):
        alternatives = list(session.alternatives.select_related("experiment", "setup__station"))
        groups = load_catalogue(session.role, alternatives)
        for group in groups:
            for entry in group["entries"]:
                entry["computable"] = is_computable(entry, session.role)
                entry["selected"] = entry["key"] in selected
        context = self.ui_context(session, groups=groups, n_selected=len(selected))
        return render(request, self.template_name, context)

    def post(self, request, token):
        session = get_user_session(request, token)
        keys = request.POST.getlist("criteria")
        alternatives = list(session.alternatives.select_related("experiment", "setup__station"))
        catalogue = entries_by_key(session.role, alternatives)
        keys = [key for key in keys if key in catalogue]
        if not keys:
            messages.error(request, "Select at least one criterion.")
            return self.render_page(request, session, set())
        changed = sync_criteria(session, [catalogue[key] for key in keys])
        session.refresh_from_db(fields=["status"])
        if not changed and session.status in DONE:
            return redirect("dss_ui:matrix", token=session.token)
        ensure_calculation(session)
        return redirect("dss_ui:calculate", token=session.token)


@transaction.atomic
def sync_criteria(session, entries: list[dict]) -> bool:
    """Make the session's criteria and groups match the selected catalogue
    entries. Returns whether they changed."""
    role = session.role
    keep = {entry["key"] for entry in entries}
    session.all_criteria.exclude(key__in=keep).delete()
    existing = set(session.all_criteria.values_list("key", flat=True))
    names = set(session.all_criteria.values_list("name", flat=True))
    changed = bool(existing - keep)
    for entry in entries:
        group_name = "DPP" if entry["source"] == "dpp" else entry["group"][:100]
        if entry["key"] in existing:
            if entry.get("unit"):  # e.g. a unit that was added to the catalogue
                session.all_criteria.filter(key=entry["key"], unit="").update(unit=entry["unit"][:30])
            # e.g. a DPP attribute selected before the DPP groups were merged
            group, _ = CritGroup.objects.get_or_create(session=session, name=group_name)
            session.all_criteria.filter(key=entry["key"]).exclude(group=group).update(group=group)
            continue
        group, _ = CritGroup.objects.get_or_create(session=session, name=group_name)
        computable = is_computable(entry, role)
        name = entry["label"]
        if name in names:  # Names must be unique in a session
            name = f"{name} ({entry['group']})"
        names.add(name)
        Criterion.objects.create(
            session=session, group=group, name=name[:100], key=entry["key"],
            source=entry["source"] if computable else Criterion.Source.MANUAL,
            direction=direction(entry), unit=entry.get("unit", "")[:30],
            mandatory=not computable, used=True,
        )
        changed = True
    session.groups.filter(criteria__isnull=True).delete()
    if changed:
        mark_changed(session)
    return changed


# -----------------------------------
# Step 3: calculation and performance matrix
# -----------------------------------

class CalculateView(UiContextMixin, View):
    step_key = "matrix"
    template_name = "dss/calculating.html"

    def get(self, request, token):
        session = get_user_session(request, token)
        if session.status in DONE:
            return redirect("dss_ui:matrix", token=session.token)
        context = self.ui_context(session, stalled=is_stalled(session))
        return render(request, self.template_name, context)

    def post(self, request, token):
        session = get_user_session(request, token)
        ensure_calculation(session)
        return redirect("dss_ui:calculate", token=session.token)


class CalculationStatusView(LoginRequiredMixin, View):
    """JSON for the progress page."""
    def get(self, request, token):
        session = get_user_session(request, token)
        return JsonResponse({
            "status": session.status,
            "stalled": is_stalled(session),
            "progress": session.progress,
            "error": session.error_message,
            "matrix_url": reverse("dss_ui:matrix", kwargs={"token": session.token}),
        })


def _midpoint(value):
    if isinstance(value, (list, tuple)):
        return (value[0] + value[1]) / 2
    return value


def _format_value(value) -> str:
    if isinstance(value, (list, tuple)):
        return f"{format_number(value[0])} – {format_number(value[1])}"
    return format_number(value) if isinstance(value, (int, float)) else str(value)


def _sliders(session, criterion, kind: str, values) -> dict | None:
    """The threshold sliders of a matrix row: see matrix_rows."""
    thresholds = thresholds_of(session, criterion, kind, values)
    if kind == QUALITATIVE:
        return {"v": thresholds["v"]}
    width = spread(values)
    if kind == BINARY or width <= 0:
        return None
    step = slider_step(width)
    v = thresholds["v"]
    return {
        "max": width, "step": step, "veto_max": width + step,
        "q": min(thresholds["q"], width), "p": min(thresholds["p"], width),
        "v": None if v is None or v > width else v,
    }


def matrix_rows(session, form: MissingValuesForm | None = None) -> list[dict]:
    """Performance matrix: one row per criterion, cells coloured from red
    (worst) to green (best) within the row, following its direction.

    Rows with values the user enters (manual criteria, and parameters that
    some alternatives lack) are `editable`, with `inputs`: the fields of
    `form` (a MissingValuesForm): {alternative, field}, with field None for
    calculated cells.
    `missing` rows still lack a value.

    `kind` (dss.thresholds) and `sliders` give the threshold sliders:
    {max, step, veto_max, q, p, v}, in the unit of the criterion, with
    v None for no veto (the slider at veto_max). None for binary criteria
    and criteria whose values are all equal."""
    alternatives = list(session.alternatives.order_by("pk"))
    catalogue = entries_by_key(session.role, alternatives)
    form = form or MissingValuesForm(session)
    form_rows = {row["criterion"].pk: row for row in form.rows}
    rows = []
    for criterion in session.criteria.select_related("group").order_by("group__name", "name"):
        binary = is_yes_no(catalogue.get(criterion.key, {}))
        values = [alt.values.get(criterion.name) for alt in alternatives]
        mids = [_midpoint(v) for v in values]
        numbers = [m for m in mids if isinstance(m, (int, float))]
        try:
            target = float(criterion.direction)
        except ValueError:
            target = None

        def score(m):
            if target is not None:
                return -abs(m - target)
            return -m if criterion.direction == "min" else m

        scores = [score(m) if isinstance(m, (int, float)) else None for m in mids]
        valid = [s for s in scores if s is not None]
        low, high = (min(valid), max(valid)) if valid else (0, 0)
        cells = []
        for value, s in zip(values, scores):
            if s is None or high == low:
                share = None
            else:
                share = (s - low) / (high - low)
            cells.append({
                "value": value,
                "text": ("✓" if value else "✗") if binary and value is not None else
                        ("" if value is None else _format_value(value)),
                "uncertain": isinstance(value, (list, tuple)),
                "hue": None if share is None else round(share * 120),
                "best": share == 1 and len(numbers) > 1,
            })
        form_row = form_rows.get(criterion.pk)
        kind = criterion_kind(criterion, catalogue.get(criterion.key, {}), alternatives)
        rows.append({
            "criterion": criterion, "cells": cells, "binary": binary, "kind": kind,
            "sliders": _sliders(session, criterion, kind, values),
            "missing": any(value is None for value in values),
            "editable": form_row is not None,
            "inputs": [
                {"alternative": alt, "field": field} for alt, field in zip(alternatives, form_row["cells"])
            ] if form_row else None,
            "errors": form_row is not None and any(f is not None and f.errors for f in form_row["cells"]),
        })
    return rows


class PerformanceMatrixView(UiContextMixin, View):
    """Step 3: the performance matrix. Values that the calculation cannot
    provide are entered per row (criterion) in an inline form."""
    step_key = "matrix"
    template_name = "dss/performance_matrix.html"

    def render_page(self, request, session, form=None):
        context = self.ui_context(
            session, alternatives=session.alternatives.order_by("pk"),
            rows=matrix_rows(session, form), warnings=session.progress.get("warnings", []),
            n_unfilled=len(unfilled_cells(session)),
        )
        return render(request, self.template_name, context)

    def get(self, request, token):
        session = get_user_session(request, token)
        if session.status not in DONE:
            return redirect("dss_ui:calculate", token=session.token)
        return self.render_page(request, session)

    def post(self, request, token):
        """Save the entered values of one row, or (action=thresholds) the
        thresholds of the sliders, then go to step 4."""
        session = get_user_session(request, token)
        if session.status not in DONE:
            return redirect("dss_ui:calculate", token=session.token)
        if request.POST.get("action") == "thresholds":
            return self.save_thresholds(request, session)
        pk = request.POST.get("criterion", "")
        if not pk.isdigit():
            raise Http404("No such criterion.")
        criterion = get_object_or_404(Criterion, pk=pk, session=session, used=True)
        form = MissingValuesForm(session, request.POST, criterion=criterion)
        if not form.is_valid():
            return self.render_page(request, session, form)
        form.save()
        if session.status in HAS_RESULTS:
            # The results (and a decision based on them) no longer match the matrix
            session.status = McdaSession.Status.CALCULATED
            session.save(update_fields=["status"])
        messages.success(request, f"Saved the values of '{criterion.name}'.")
        return redirect(f"{reverse('dss_ui:matrix', kwargs={'token': session.token})}#crit-{criterion.pk}")

    def save_thresholds(self, request, session):
        form = ThresholdSlidersForm(session, request.POST)
        if not form.is_valid():
            for field, errors in form.errors.items():
                label = form.fields[field].label if field in form.fields else ""
                messages.error(request, f"{label}: {' '.join(errors)}" if label else " ".join(errors))
            return self.render_page(request, session)
        ensure_thresholds(session)  # Binary criteria
        form.save()
        if unfilled_cells(session):
            messages.success(request, "Saved the thresholds.")
            return redirect("dss_ui:matrix", token=session.token)
        return redirect("dss_ui:set-mcda", token=session.token, part=1)


# -----------------------------------
# Step 4: MCDA preferences
# -----------------------------------

def setup_context(session=None) -> dict:
    """Options of part 4.1, each {value, label, hint}.
    Hints help users who aren't MCDA experts."""
    return {
        "scenario_options": [
            {"value": "deterministic", "label": "Fixed",
             "hint": "Criteria have a fixed importance."},
            {"value": "random",  "label": "Random",
            "hint": "All possible distributions of importance are tested."},
            {"value": "bounded", "label": "Interval",
            "hint": "Give the minimum and maximum weight of criteria."},
            {"value": "ordered", "label": "Ordered",
            "hint": "Rank the criteria from most to least important."},
            # {"value": "bounded_ordered", "label": "Bounded ordered",
            # "hint": "Both lower and upper bounds, and an importance order apply."},
        ],
        "method_options": [
            {"value": "simple", "label": "None",
             "hint": "Thresholds are ignored."},
            {"value": "promethee_like", "label": "Indifference",
             "hint": "Apply indifference thresholds."},
            {"value": "promethee", "label": "+ Preference",
             "hint": "Apply indifference and preference thresholds."},
        ],
        "weight_mode_options": [
            {"value": "equal", "image": "img/weight_mode/equal.svg", "label": "Equal",
             "hint": "All criteria have the same weight."},
            {"value": "flat", "image": "img/weight_mode/flat.svg", "label": "Flat",
             "hint": "One weight per criterion."},
            {"value": "group", "image": "img/weight_mode/group.svg", "label": "Group",
             "hint": "Criteria are grouped; weights are equal within a group."},
            {"value": "hierarchical", "image": "img/weight_mode/hierarchical.svg", "label": "Hierarchical",
             "hint": "Group weights and criterion weights."},
        ],
        # In order of strictness, for the slider
        "veto_type_options": [
            {"value": "no",   "label": "None",
             "hint": "No veto: a large disadvantage on one criterion can be "
                     "made up for by the other criteria."},
            {"value": "soft", "label": "Soft",
             "hint": "An alternative that is much worse than another on some criterion "
                     "gets a lower score."},
            {"value": "hard", "label": "Hard",
             "hint": "An alternative that is much worse than another on some criterion "
                     "cannot be preferred to it."},
        ],
    }


# Threshold columns of part 4.2: (field prefix, heading, description)
THRESHOLD_COLUMNS = {
    "indifference": ("Indifference", "Smaller differences between two alternatives are ignored: "
                     "both count as equally good on this criterion."),
    "preference": ("Preference", "From this difference on, the better alternative is fully "
                   "preferred. Between the indifference and preference thresholds, the "
                   "preference grows step by step."),
    "veto": ("Veto", "An alternative that is worse than another by at least this much is "
             "excluded (hard veto) or penalised (soft veto), whatever its other scores. "
             "Empty: no veto on this criterion."),
}


def weights_context(session) -> dict:
    """Context of part 4.2: depends on the choices of part 4.1."""
    criteria = list(session.criteria.order_by("group__name", "name"))
    group_names = used_group_names(session)
    criteria_by_group = {
        group: [crit.name for crit in criteria if crit.group.name == group]
        for group in group_names
    }
    kinds = [kind for kind, applies in WeightsThresholdsForm.THRESHOLDS if applies(session)]
    switches = []
    if session.scenario != "random":
        if session.weight_mode in ("group", "hierarchical"):
            switches.append({"name": "hierarchical", "label": "Weights of the criteria within each group",
                             "on": session.weight_mode == "hierarchical"})
        if session.scenario in ("deterministic", "bounded"):
            switches.append({"name": "intervals", "label": "Intervals instead of fixed weights",
                             "on": session.scenario == "bounded"})
    return {
        "switches": switches,
        "criteria": [crit.name for crit in criteria],
        "units": {crit.name: crit.unit for crit in criteria},
        "groups": group_names,
        "criteria_by_group": criteria_by_group,
        "threshold_columns": [(kind, *THRESHOLD_COLUMNS[kind]) for kind in kinds],
        "weight_range": session.scenario.startswith("bounded"),
        "has_previous": McdaDefaults.objects.filter(user=session.user_id).exists(),
    }


def sampling_context(session) -> dict:
    """Context of part 4.3: the used criteria and groups, and for
    hierarchical weights the criteria in each group."""
    criteria = session.criteria
    groups = {crit.group for crit in criteria}
    if session.weight_mode == "hierarchical":
        criteria_by_group = {
            group.name: [c.name for c in group.criteria.filter(used=True)]
            for group in groups
        }
    else:
        criteria_by_group = {}
    return {
        "groups": list(groups),
        "criteria": list(criteria),
        "criteria_by_group": criteria_by_group,
    }


def decision_status(session) -> str:
    """The status of a session with results: DECIDED while PD recommends one
    of its experiments, else COMPLETE (KAM decides again by starting a DPP)."""
    if session.role == McdaSession.Role.PD and session.alternatives.filter(
            experiment__recommended=True).exists():
        return McdaSession.Status.DECIDED
    return McdaSession.Status.COMPLETE


def run_mcda(session) -> None:
    """Run the MCDA of `session` and store its Results and plots.
    Also deletes expired Results of all sessions.
    Raises RuntimeError if the MCDA fails."""
    Results.delete_expired()
    results, plots, title = mcda(session.build_config())
    svgs = {name: fig_to_bytes(fig).decode("utf-8") for name, fig in plots.items()}
    with transaction.atomic():
        result, _ = Results.objects.update_or_create(
            session=session,
            defaults={
                "title": title.replace("_", " ").title().replace("maa", "MAA"),
                "sections": _build_sections(results),
                "computed_at": timezone.now(),
            },
        )
        result.plot_set.all().delete()
        ResultPlot.objects.bulk_create(
            ResultPlot(results=result, name=name, svg=svg) for name, svg in svgs.items()
        )
        session.status = decision_status(session)
        session.save(update_fields=["status"])


# Part 4.1 for a user without MCDA defaults: the simplest analysis
SIMPLEST_SETUP = {"weight_mode": "equal", "scenario": "deterministic",
                  "method": "simple", "veto_type": "no"}


def session_settings(session) -> dict:
    """The MCDA settings of `session`, as McdaDefaults stores them, and its
    thresholds (which are not copied to the defaults)."""
    fields = (*McdaDefaults.SETTINGS_FIELDS, "thresholds", "veto_thresholds")
    return {f: getattr(session, f) for f in fields}


class McdaSettings(UiContextMixin, View):
    """Step 4: MCDA preferences in 3 parts: 4.1 analysis setup,
    4.2 weights & thresholds (skipped when there is nothing to set),
    4.3 sampling & ranking (for uncertain scenarios).
    After the last part, runs the MCDA and shows the results.

    Saved settings become the user's McdaDefaults: they prefill part 4.1 of
    new sessions, and part 4.2 offers to apply them ("?previous=1").
    """
    step_key = "mcda"
    PARTS = {
        1: (BaseConfigForm, "dss/mcda_setup.html", setup_context),
        2: (WeightsThresholdsForm, "dss/mcda_weights.html", weights_context),
        3: (SamplingConfigForm, "dss/mcda_sampling.html", sampling_context),
    }
    # The settings each part saves (and copies to the user's McdaDefaults)
    PART_FIELDS = {
        1: ("scenario", "method", "weight_mode", "veto_type"),
        2: ("group_weights", "local_weights", "criterion_weights", "penalty_factor"),
        3: ("n_samples", "group_ranks", "local_ranks", "crit_ranks"),
    }

    @staticmethod
    def _has_weights_or_thresholds(session) -> bool:
        """Whether part 4.2 has anything to set."""
        return bool(WeightsThresholdsForm(session).fields)

    def _next_part(self, part: int, session) -> int | None:
        if part == 1 and self._has_weights_or_thresholds(session):
            return 2
        if part <= 2 and (session.scenario != "deterministic" or session.has_uncertain_values()):
            return 3  # Sampling is needed for uncertain weights or uncertain values
        return None

    def _previous_part(self, part: int, session) -> int | None:
        if part == 3 and not self._has_weights_or_thresholds(session):
            return 1
        return part - 1 or None

    def get_form(self, part: int, session, data=None, previous: bool = False):
        """The form of `part`. Without data, prefilled with the session's
        settings; part 4.1 of a new session (and with `previous`, any part)
        with the user's defaults, else the simplest setup."""
        form_class = self.PARTS[part][0]
        if data is not None:
            return form_class(data) if part == 1 else form_class(session, data)
        defaults = McdaDefaults.objects.filter(user=session.user_id).first()
        saved = session_settings(session)
        if part == 1:
            if session.scenario is None or previous:  # Not chosen yet
                saved = defaults.values if defaults else {}
            return form_class(initial={
                name: saved.get(name) or simplest for name, simplest in SIMPLEST_SETUP.items()
            })
        form = form_class(session)
        if previous and defaults:
            # Thresholds are the session's own (differences in the units of its values)
            form.initial_from(saved)
            form.initial_from({k: v for k, v in defaults.values.items()
                               if k not in ("thresholds", "veto_thresholds")})
        elif not previous:
            form.initial_from(saved)
            if defaults and part == 3 and not session.n_samples:
                form.initial_from(defaults.values)
        return form

    def render_part(self, request, part: int, session, form):
        part_context = self.PARTS[part][2](session)
        previous_part = self._previous_part(part, session)
        back_url = (
            reverse("dss_ui:set-mcda", kwargs={"token": session.token, "part": previous_part})
            if previous_part else reverse("dss_ui:matrix", kwargs={"token": session.token})
        )
        context = self.ui_context(
            session, form=form, part=part, back_url=back_url, **part_context
        )
        return render(request, self.PARTS[part][1], context)

    def _check(self, request, token, part: int):
        """The session, or a response to return instead."""
        if part not in self.PARTS:
            raise Http404("No such step.")
        session = get_user_session(request, token)
        if session.status not in DONE:
            return session, redirect("dss_ui:calculate", token=session.token)
        if unfilled_cells(session):
            messages.error(request, "First fill in the empty rows of the performance matrix.")
            return session, redirect("dss_ui:matrix", token=session.token)
        ensure_thresholds(session)  # When step 3 was not submitted
        return session, None

    # Switches of part 4.2: {name: (session field, {value: switched value})}
    SWITCHES = {
        "hierarchical": ("weight_mode", {"group": "hierarchical", "hierarchical": "group"}),
        "intervals": ("scenario", {"deterministic": "bounded", "bounded": "deterministic"}),
    }

    @staticmethod
    def _draft_key(session) -> str:
        return f"mcda_draft_{session.token}"

    @staticmethod
    def _apply_draft(form, draft: dict) -> None:
        """Fill `form` (part 4.2) with the values entered before a switch,
        each weight converted to a range or a single value as the form needs."""
        for name, raw in draft.items():
            if name not in form.fields or not raw.strip():
                continue
            if name.startswith(("group_weight_", "local_weight_")):
                try:
                    numbers = [float(x) for x in raw.split(",")]
                except ValueError:
                    continue
                if form.weight_range:
                    raw = f"{numbers[0]:g}, {numbers[-1]:g}"
                else:
                    raw = f"{sum(numbers) / len(numbers):g}"
            form.initial[name] = raw

    def switch(self, request, session):
        """Part 4.2: change the weight mode or scenario, keeping the entries."""
        field, values = self.SWITCHES.get(request.POST.get("switch"), (None, {}))
        if getattr(session, field or "", None) in values:
            setattr(session, field, values[getattr(session, field)])
            session.save(update_fields=[field])
            if session.user_id:
                defaults, _ = McdaDefaults.objects.get_or_create(user_id=session.user_id)
                defaults.update_from(session, (field,))
            request.session[self._draft_key(session)] = {
                name: value for name, value in request.POST.items()
                if name not in ("csrfmiddlewaretoken", "switch")
            }
        return redirect("dss_ui:set-mcda", token=session.token, part=2)

    def get(self, request, token, part: int):
        session, response = self._check(request, token, part)
        if response:
            return response
        if part == 2 and not self._has_weights_or_thresholds(session):
            return redirect("dss_ui:set-mcda", token=session.token, part=1)  # Skipped
        previous = request.GET.get("previous") == "1"
        if previous:
            messages.info(request, "Your previous settings are filled in. Save to use them.")
        form = self.get_form(part, session, previous=previous)
        draft = request.session.pop(self._draft_key(session), None) if part == 2 else None
        if draft:
            self._apply_draft(form, draft)
        return self.render_part(request, part, session, form)

    def post(self, request, token, part: int):
        session, response = self._check(request, token, part)
        if response:
            return response
        if part == 2 and "switch" in request.POST:
            return self.switch(request, session)
        form = self.get_form(part, session, data=request.POST)
        if not form.is_valid():
            return self.render_part(request, part, session, form)
        form.save(session)
        if session.user_id:
            defaults, _ = McdaDefaults.objects.get_or_create(user_id=session.user_id)
            defaults.update_from(session, self.PART_FIELDS[part])
        if part == 1 and not self._has_weights_or_thresholds(session):
            # Part 4.2 is skipped: save its empty form (no thresholds), but
            # keep the user's previous weights and thresholds as defaults
            skipped = WeightsThresholdsForm(session, {})
            if skipped.is_valid():
                skipped.save(session)

        next_part = self._next_part(part, session)
        if next_part:
            return redirect("dss_ui:set-mcda", token=session.token, part=next_part)
        try:
            run_mcda(session)
        except RuntimeError as e:
            return render(request, "dss/error.html", {"error": e})
        return redirect("results", token=session.token)


# -----------------------------------
# Step 5: results actions
# -----------------------------------

class RecommendView(LoginRequiredMixin, View):
    """PD: mark the experiment of an alternative as (not) recommended for KAM."""
    def post(self, request, token, pk):
        session = get_user_session(request, token)
        alternative = get_object_or_404(DecisionMatrix, pk=pk, session=session)
        experiment = alternative.experiment
        if experiment is None:
            raise Http404("This alternative has no experiment.")
        experiment.recommended = request.POST.get("recommended") == "1"
        experiment.save(update_fields=["recommended"])
        if session.status in HAS_RESULTS:
            session.status = decision_status(session)
            session.save(update_fields=["status"])
        state = "recommended" if experiment.recommended else "no longer recommended"
        messages.success(request, f"{experiment} is {state} for key account managers.")
        return redirect("results", token=session.token)


# -----------------------------------
# KAM 6: DPP metadata
# -----------------------------------

class DppMetadataView(UiContextMixin, View):
    """Collect the data a DPP needs for the supply chain of one alternative,
    then continue on the Publisher page of the dpp app."""
    step_key = "dpp"
    template_name = "dss/dpp_metadata.html"

    def objects(self, request, token, pk):
        session = get_user_session(request, token)
        alternative = get_object_or_404(DecisionMatrix, pk=pk, session=session)
        line = alternative.production_line
        if line is None:
            messages.error(request, "This alternative has no supply chain. Calculate the matrix again.")
            raise _Redirect(reverse("results", kwargs={"token": session.token}))
        return session, alternative, line

    def forms(self, request, line, data=None):
        product = line.final_product
        publisher = getattr(line, "publisher", None)
        defaults = defaults_for(request.user)
        initial = defaults.as_initial() if defaults and publisher is None else {}
        if publisher is None:
            initial.setdefault("amount", 1)
            operator = line.facility.operator if line.facility else None
            if operator is not None:
                initial.setdefault("issuer", operator.pk)
                initial.setdefault("reo", operator.pk)
        properties = getattr(product, "properties", None)
        props_initial = {}
        if properties is None:
            # The product weight: its materials, per unit of good output
            weight = sum(
                ex.amount for ex in line.bop.get(functional_flow=product).prod_exchanges.filter(
                    direction="in", type="prod")
            )
            props_initial = {"weight": round(weight, 6), "weight_unit": "kg"}
        return (
            PublisherForm(data, instance=publisher, initial=initial, prefix="pub"),
            PropertiesForm(data, instance=properties, initial=props_initial, prefix="prop"),
            DetailsForm(data, instance=getattr(product, "details", None), prefix="det"),
        )

    def render_page(self, request, session, alternative, forms):
        context = self.ui_context(session, alternative=alternative, forms=forms,
                                  publisher_form=forms[0], properties_form=forms[1],
                                  details_form=forms[2])
        return render(request, self.template_name, context)

    def get(self, request, token, pk):
        try:
            session, alternative, line = self.objects(request, token, pk)
        except _Redirect as r:
            return redirect(r.url)
        if session.status == McdaSession.Status.COMPLETE:
            # "Create DPP" on the results page: KAM chose this setup
            session.status = McdaSession.Status.DECIDED
            session.save(update_fields=["status"])
        return self.render_page(request, session, alternative, self.forms(request, line))

    def post(self, request, token, pk):
        try:
            session, alternative, line = self.objects(request, token, pk)
        except _Redirect as r:
            return redirect(r.url)
        forms = self.forms(request, line, request.POST)
        if not all(form.is_valid() for form in forms):
            return self.render_page(request, session, alternative, forms)
        publisher_form, properties_form, details_form = forms
        product = line.final_product
        with transaction.atomic():
            properties = properties_form.save(commit=False)
            properties.product = product
            properties.save()
            details = details_form.save(commit=False)
            details.product = product
            details.save()
            publisher = publisher_form.save(commit=False)
            publisher.production_line = line
            publisher.save()
            if publisher_form.cleaned_data.get("save_as_defaults"):
                defaults, _ = DppDefaults.objects.get_or_create(user=request.user)
                defaults.update_from(publisher)
        messages.success(request, "DPP data saved. Run the steps below to create the DPPs.")
        return redirect("dpp:publisher_detail", pk=publisher.pk)


class _Redirect(Exception):
    def __init__(self, url):
        self.url = url
