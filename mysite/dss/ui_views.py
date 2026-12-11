"""UI-driven DSS workflow for process developers (PD) and key account
managers (KAM). The API views in views.py stay available.

PD:  welcome → 1 experiments → 2 criteria → 3 missing values → 4 calculation
     and performance matrix → 5 MCDA preferences (McdaWizardView) → 6 results.
KAM: welcome → 1a stations → 1 setups → 2-6 as PD → 7 DPP metadata.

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
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View
from django.views.generic import CreateView, ListView, TemplateView

from .catalogue import direction, entries_by_key, is_computable, load_catalogue, missing_cells
from .forms import MissingValuesForm
from .models import (
    CritGroup, Criterion, DecisionMatrix, DppDefaults, Experiment, McdaSession,
    WeldingSetup, WeldStation,
)
from .tasks import is_stalled, start_calculation
from .ui_forms import (
    DetailsForm, PropertiesForm, PublisherForm, SetupFormSet, StationCreateForm, StationForm,
    defaults_for,
)

ROLES = dict(McdaSession.Role.choices)
# Criteria selected when a session's criteria are chosen for the first time
DEFAULT_CRITERIA = {
    "pd": ["kpi:Process energy use", "kpi:Process carbon footprint", "kpi:Operating costs"],
    "kam": ["kpi:Process energy use", "kpi:Process carbon footprint", "kpi:Total production costs",
            "kpi:Maintenance costs", "kpi:Production cycle time", "kpi:Product carbon footprint",
            "kpi:Scrap rate", "kpi:Recyclability"],
}
DONE = (McdaSession.Status.CALCULATED, McdaSession.Status.COMPLETE)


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
    has_criteria = session is not None and session.criteria.exists()
    if role == "kam":
        first = [("stations", "Stations", url("stations")),
                 ("select", "1. Setups", url("kam_edit", token=token) if token else url("kam_setups"))]
    else:
        first = [("select", "1. Experiments", url("pd_edit", token=token) if token else url("pd_select"))]
    later = [
        ("criteria", "2. Criteria", url("criteria", token=token) if token else None),
        ("values", "3. Missing values", url("values", token=token) if has_criteria else None),
        ("matrix", "4. Performance", url("matrix", token=token) if calculated else None),
        ("mcda", "5. Preferences", reverse("wizard", kwargs={"token": token, "step": 2}) if calculated else None),
        ("results", "6. Results",
         reverse("results", kwargs={"token": token}) if session is not None and hasattr(session, "results") else None),
    ]
    if role == "kam":
        later.append(("dpp", "7. DPP", None))
    return [{"key": key, "label": label, "url": link, "current": key == current}
            for key, label, link in first + later]


class UiContextMixin(LoginRequiredMixin):
    """The role comes from the decision session; pages shown before a session
    exists (step 1 and the stations) belong to one role, set by `role`."""
    step_key = ""
    role = None

    def ui_context(self, session=None, **kwargs) -> dict:
        role = session.role if session else self.role
        return {"session": session, "role": role, "role_name": ROLES.get(role, ""),
                "ui_steps": steps(session, role, self.step_key) if role else [], **kwargs}


# -----------------------------------
# Welcome
# -----------------------------------

class WelcomeView(UiContextMixin, TemplateView):
    template_name = "dss/ui/welcome.html"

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
    template_name = "dss/ui/experiment_select.html"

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
        return redirect("dss_ui:criteria", token=session.token)


def mark_changed(session) -> None:
    """Inputs changed: the matrix must be calculated again."""
    if session.status != McdaSession.Status.CALCULATING:
        session.status = McdaSession.Status.DRAFT
        session.save(update_fields=["status"])


# -----------------------------------
# KAM 1a: welding stations
# -----------------------------------

class StationListView(UiContextMixin, ListView):
    step_key = "stations"
    role = McdaSession.Role.KAM
    model = WeldStation
    template_name = "dss/ui/station_list.html"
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
    step_key = "stations"
    role = McdaSession.Role.KAM
    model = WeldStation
    form_class = StationCreateForm
    template_name = "dss/ui/station_form.html"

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


# -----------------------------------
# KAM 1: welding setups
# -----------------------------------

class SetupBuilderView(UiContextMixin, View):
    step_key = "select"
    role = McdaSession.Role.KAM
    template_name = "dss/ui/setup_builder.html"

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
                name = f"Setup {setup.pk}: {setup.experiment} on {setup.station}"[:100]
                if alternative is None:
                    DecisionMatrix.objects.create(
                        session=session, name=name, setup=setup, experiment=setup.experiment,
                    )
                else:
                    alternative.name, alternative.experiment = name, setup.experiment
                    alternative.save(update_fields=["name", "experiment"])
            mark_changed(session)
        return redirect("dss_ui:criteria", token=session.token)


# -----------------------------------
# Step 2: criteria
# -----------------------------------

class CriteriaSelectView(UiContextMixin, View):
    step_key = "criteria"
    template_name = "dss/ui/criteria_select.html"

    def get(self, request, token):
        session = get_user_session(request, token)
        selected = set(session.criteria.values_list("key", flat=True))
        if not session.all_criteria.exists():
            alternatives = list(session.alternatives.select_related("experiment", "setup__station"))
            selected = set(DEFAULT_CRITERIA[session.role]) | {
                key for key, entry in entries_by_key(session.role, alternatives).items()
                if key.startswith(("quality:", "productivity:"))
            }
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
        sync_criteria(session, [catalogue[key] for key in keys])
        if missing_cells(session):
            return redirect("dss_ui:values", token=session.token)
        return redirect("dss_ui:calculate", token=session.token)


@transaction.atomic
def sync_criteria(session, entries: list[dict]) -> None:
    """Make the session's criteria and groups match the selected catalogue entries."""
    role = session.role
    keep = {entry["key"] for entry in entries}
    session.all_criteria.exclude(key__in=keep).delete()
    existing = set(session.all_criteria.values_list("key", flat=True))
    names = set(session.all_criteria.values_list("name", flat=True))
    changed = bool(existing - keep)
    for entry in entries:
        if entry["key"] in existing:
            continue
        group, _ = CritGroup.objects.get_or_create(session=session, name=entry["group"][:100])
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


# -----------------------------------
# Step 3: missing values
# -----------------------------------

class MissingValuesView(UiContextMixin, View):
    step_key = "values"
    template_name = "dss/ui/missing_values.html"

    def get(self, request, token):
        session = get_user_session(request, token)
        return self.render_page(request, session, MissingValuesForm(session))

    def render_page(self, request, session, form):
        return render(request, self.template_name, self.ui_context(session, form=form))

    def post(self, request, token):
        session = get_user_session(request, token)
        form = MissingValuesForm(session, request.POST)
        if not form.is_valid():
            return self.render_page(request, session, form)
        form.save()
        if session.status != McdaSession.Status.CALCULATING or is_stalled(session):
            start_calculation(session)
        return redirect("dss_ui:calculate", token=session.token)


# -----------------------------------
# Step 4: calculation and performance matrix
# -----------------------------------

class CalculateView(UiContextMixin, View):
    step_key = "matrix"
    template_name = "dss/ui/calculating.html"

    def get(self, request, token):
        session = get_user_session(request, token)
        if session.status in DONE:
            return redirect("dss_ui:matrix", token=session.token)
        context = self.ui_context(session, stalled=is_stalled(session))
        return render(request, self.template_name, context)

    def post(self, request, token):
        session = get_user_session(request, token)
        if any(alt.values.get(c.name) is None for c, alt in missing_cells(session)):
            messages.error(request, "First enter the missing values.")
            return redirect("dss_ui:values", token=session.token)
        if session.status != McdaSession.Status.CALCULATING or is_stalled(session):
            start_calculation(session)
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
        return f"{value[0]:.4g} – {value[1]:.4g}"
    return f"{value:.4g}" if isinstance(value, float) else str(value)


def matrix_rows(session) -> list[dict]:
    """Performance matrix: one row per criterion, cells coloured from red
    (worst) to green (best) within the row, following its direction."""
    alternatives = list(session.alternatives.order_by("pk"))
    catalogue = entries_by_key(session.role, alternatives)
    rows = []
    for criterion in session.criteria.select_related("group").order_by("group__name", "name"):
        binary = catalogue.get(criterion.key, {}).get("type") == "binary"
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
                        ("–" if value is None else _format_value(value)),
                "uncertain": isinstance(value, (list, tuple)),
                "hue": None if share is None else round(share * 120),
                "best": share == 1 and len(numbers) > 1,
            })
        rows.append({"criterion": criterion, "cells": cells, "binary": binary})
    return rows


class PerformanceMatrixView(UiContextMixin, View):
    step_key = "matrix"
    template_name = "dss/ui/performance_matrix.html"

    def get(self, request, token):
        session = get_user_session(request, token)
        if session.status not in DONE:
            return redirect("dss_ui:calculate", token=session.token)
        context = self.ui_context(
            session, alternatives=session.alternatives.order_by("pk"),
            rows=matrix_rows(session), warnings=session.progress.get("warnings", []),
        )
        return render(request, self.template_name, context)


# -----------------------------------
# Step 6: results actions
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
        state = "recommended" if experiment.recommended else "no longer recommended"
        messages.success(request, f"{experiment} is {state} for key account managers.")
        return redirect("results", token=session.token)


# -----------------------------------
# KAM 7: DPP metadata
# -----------------------------------

class DppMetadataView(UiContextMixin, View):
    """Collect the data a DPP needs for the supply chain of one alternative,
    then continue on the Publisher page of the dpp app."""
    step_key = "dpp"
    template_name = "dss/ui/dpp_metadata.html"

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
