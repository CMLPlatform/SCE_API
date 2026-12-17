"""Forms of the UI-driven DSS workflow (see ui_views.py)."""
from django import forms
from django.forms import BaseModelFormSet, modelformset_factory

from dpp.models import Company, DppDetails, ProductProperties, Publisher

from .models import DppDefaults, Experiment, WeldingSetup, WeldStation
from .serializers import load_process_defaults

QUALITATIVE = ("low", "medium", "high")


class StationForm(forms.ModelForm):
    """Inline edit of a station in the station list, its fields side by side."""
    class Meta:
        model = WeldStation
        fields = ["name", "country", "max_power_kw", "welding_station_power_kw",
                  "n_operators", "maintenance_costs", "capex"]
        labels = {"country": "Location", "maintenance_costs": "Maintenance (€/year)",
                  "capex": "CAPEX (€)", "n_operators": "Operators"}


def base_material(experiment: Experiment) -> str | None:
    """'steel' or 'aluminium' (the keys of process_defaults.json),
    from the experiment's material names; None if unknown or mixed."""
    found = set()
    for material in experiment.materials:
        name = str(material.get("name", "")).lower()
        if "alumin" in name:
            found.add("aluminium")
        if "steel" in name:
            found.add("steel")
    return found.pop() if len(found) == 1 else None


def process_choices() -> list[tuple[str, str]]:
    """All pre-/post-process names, as (name, label). A process that applies
    to only some base materials says so: "Pickling (steel only)"."""
    defaults = load_process_defaults()
    choices = []
    for name in sorted({p for processes in defaults.values() for p in processes}):
        label = name.replace("_", " ").capitalize()
        materials = [m for m, processes in defaults.items() if name in processes]
        if len(materials) < len(defaults):
            label += f" ({', '.join(materials)} only)"
        choices.append((name, label))
    return choices


def default_process_time(name: str, material: str | None) -> float | list[float]:
    """The time range (min) of a process for a base material, from
    process_defaults.json; any material that has the process otherwise."""
    defaults = load_process_defaults()
    for key in ([material] if material in defaults else []) + list(defaults):
        process = defaults[key].get(name, {})
        if "time_min" in process:
            low, high = process["time_min"]
            return low if low == high else [low, high]
    return 0.0


def productivity_targets() -> dict[str, str]:
    """Target ("min", "max" or a number) of every productivity KPI of the
    stations, by name, in first-seen order."""
    targets = {}
    for productivity in WeldStation.objects.values_list("productivity", flat=True):
        for kpi in productivity:
            targets.setdefault(kpi["name"], kpi.get("target", "max"))
    return targets


def productivity_names() -> list[str]:
    """Names of all productivity KPIs of all stations, in first-seen order."""
    return list(productivity_targets())


def parse_productivity_value(value: str) -> str | float | None:
    """A productivity value as entered: "low", "medium", "high" or a number.
    None if empty; raises ValidationError otherwise."""
    value = (value or "").strip().lower()
    if not value:
        return None
    if value in QUALITATIVE:
        return value
    try:
        return float(value)
    except ValueError:
        raise forms.ValidationError('Enter "low", "medium", "high" or a number.')


class StationCreateForm(forms.ModelForm):
    """A new welding station (KAM 1a), with a value per known productivity KPI."""

    class Meta:
        model = WeldStation
        fields = [
            "name", "country", "operator", "max_power_kw", "welding_station_power_kw",
            "laser_efficiency", "n_operators", "maintenance_costs", "capex",
        ]
        labels = {"maintenance_costs": "Maintenance costs (€/year)", "capex": "CAPEX (€)"}
        help_texts = {"maintenance_costs": ""}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["name"].required = True
        self.fields["operator"].queryset = Company.objects.order_by("name")
        self.fields["operator"].help_text = "Company that operates the station (optional)."
        self.productivity_targets = productivity_targets()
        for i, (name, target) in enumerate(self.productivity_targets.items()):
            self.fields[f"prod_{i}"] = forms.CharField(
                required=False, label=name,
                help_text=f'"low", "medium", "high" or a number. Target: {target}.',
            )

    def clean(self):
        cleaned = super().clean()
        for i in range(len(self.productivity_targets)):
            try:
                cleaned[f"prod_{i}"] = parse_productivity_value(cleaned.get(f"prod_{i}"))
            except forms.ValidationError as error:
                self.add_error(f"prod_{i}", error)
        return cleaned

    def save(self, commit=True):
        station = super().save(commit=False)
        station.productivity = [
            {"name": name, "value": self.cleaned_data[f"prod_{i}"], "target": target}
            for i, (name, target) in enumerate(self.productivity_targets.items())
            if self.cleaned_data.get(f"prod_{i}") is not None
        ]
        if commit:
            station.save()
        return station


class SetupForm(forms.ModelForm):
    """One welding setup: one column of the setup builder (KAM 1)."""
    preprocesses = forms.MultipleChoiceField(
        required=False, widget=forms.SelectMultiple(attrs={"size": 5}),
        help_text="Time from the process defaults (range).",
    )
    postprocesses = forms.MultipleChoiceField(
        required=False, widget=forms.SelectMultiple(attrs={"size": 5}),
    )
    recyclability = forms.CharField(
        max_length=6, help_text='"low", "medium", "high" or a fraction (0-1).',
        widget=forms.TextInput(attrs={"list": "recyclability-options"}),
    )

    class Meta:
        model = WeldingSetup
        fields = ["experiment", "station", "cycle_time", "scrap_rate", "recyclability"]
        labels = {"cycle_time": "Cycle time (s)", "scrap_rate": "Scrap rate (0-1)"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        experiments = Experiment.objects.order_by("-recommended", "experiment_id")
        self.fields["experiment"].queryset = experiments
        self.fields["experiment"].label_from_instance = (
            lambda e: f"{e}{' ★ recommended' if e.recommended else ''}"
        )
        self.fields["station"].queryset = WeldStation.objects.order_by("name", "pk")
        choices = process_choices()
        self.fields["preprocesses"].choices = choices
        self.fields["postprocesses"].choices = choices
        # One optional override per productivity KPI known for the stations
        self.productivity_names = productivity_names()
        current = {kpi["name"]: kpi["value"] for kpi in (self.instance.productivity or [])}
        for i, name in enumerate(self.productivity_names):
            self.fields[f"prod_{i}"] = forms.CharField(
                required=False, label=name, initial=current.get(name, ""),
                widget=forms.TextInput(attrs={"placeholder": "station value"}),
            )
        if self.instance.pk:
            self.fields["preprocesses"].initial = [p["name"] for p in self.instance.preprocesses]
            self.fields["postprocesses"].initial = [p["name"] for p in self.instance.postprocesses]

    @property
    def productivity_fields(self):
        return [self[f"prod_{i}"] for i in range(len(self.productivity_names))]

    def clean_recyclability(self):
        value = self.cleaned_data["recyclability"].strip().lower()
        if value in QUALITATIVE:
            return value
        try:
            number = float(value)
        except ValueError:
            raise forms.ValidationError('Enter "low", "medium", "high" or a number from 0 to 1.')
        if not 0 <= number <= 1:
            raise forms.ValidationError("A fraction must be from 0 to 1.")
        return value

    def clean(self):
        cleaned = super().clean()
        for i in range(len(self.productivity_names)):
            try:
                cleaned[f"prod_{i}"] = parse_productivity_value(cleaned.get(f"prod_{i}"))
            except forms.ValidationError as error:
                self.add_error(f"prod_{i}", error)
        # Pre-/post-processes must apply to the experiment's base material
        # (unknown or mixed material: any process is allowed)
        experiment = cleaned.get("experiment")
        material = base_material(experiment) if experiment else None
        if material:
            applicable = load_process_defaults()[material]
            labels = dict(self.fields["preprocesses"].choices)
            for field in ("preprocesses", "postprocesses"):
                wrong = [labels[name] for name in cleaned.get(field, [])
                         if name not in applicable]
                if wrong:
                    self.add_error(field, f"Not applicable to {material}: {', '.join(wrong)}.")
        return cleaned

    def save(self, commit=True):
        setup = super().save(commit=False)
        material = base_material(setup.experiment)
        for field in ("preprocesses", "postprocesses"):
            setattr(setup, field, [
                {"name": name, "time": default_process_time(name, material)}
                for name in self.cleaned_data[field]
            ])
        station_targets = {kpi["name"]: kpi.get("target", "max") for kpi in setup.station.productivity}
        overrides = []
        for i, name in enumerate(self.productivity_names):
            value = self.cleaned_data.get(f"prod_{i}")
            if value is not None:
                overrides.append({"name": name, "value": value, "target": station_targets.get(name, "max")})
        setup.productivity = overrides
        if commit:
            setup.save()
        return setup


class BaseSetupFormSet(BaseModelFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        filled = [f for f in self.forms if f.cleaned_data and not f.cleaned_data.get("DELETE")]
        if len(filled) < 2:
            raise forms.ValidationError("Compare at least two welding setups.")


SetupFormSet = modelformset_factory(
    WeldingSetup, form=SetupForm, formset=BaseSetupFormSet,
    extra=0, can_delete=True,
)


# -----------------------------------
# KAM 7: DPP metadata
# -----------------------------------

class PublisherForm(forms.ModelForm):
    save_as_defaults = forms.BooleanField(
        required=False, initial=True, label="Save these values as my defaults",
    )

    class Meta:
        model = Publisher
        fields = [
            "amount", "registration_numbers", "gtin", "issuer", "reo", "version",
            "language", "access_link_base", "access_policy", "access_log_enabled",
            "verification_type", "credential_format", "storage_location",
            "audit_trail_mechanism", "update_interval",
        ]


class PropertiesForm(forms.ModelForm):
    class Meta:
        model = ProductProperties
        fields = ["weight", "weight_unit", "volume", "volume_unit", "includes_packaging", "density"]


class DetailsForm(forms.ModelForm):
    class Meta:
        model = DppDetails
        fields = ["CPV_code", "GS1_GPC_code", "warranty_period",
                  "spare_parts_availability_duration", "takeback_system"]


def defaults_for(user) -> DppDefaults | None:
    return DppDefaults.objects.filter(user=user).first()
