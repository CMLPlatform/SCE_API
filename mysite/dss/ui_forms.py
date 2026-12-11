"""Forms of the UI-driven DSS workflow (see ui_views.py)."""
from django import forms
from django.forms import BaseModelFormSet, modelformset_factory

from dpp.models import DppDetails, ProductProperties, Publisher

from .models import DppDefaults, Experiment, WeldingSetup, WeldStation
from .serializers import load_process_defaults

QUALITATIVE = ("low", "medium", "high")


class StationForm(forms.ModelForm):
    """Inline edit of a station's name and location (KAM 1a)."""
    class Meta:
        model = WeldStation
        fields = ["name", "country"]


def base_material(experiment: Experiment) -> str | None:
    """'steel' or 'aluminium' (the keys of process_defaults.json),
    from the experiment's material names; None if unknown or mixed."""
    found = set()
    for material in experiment.materials:
        name = str(material.get("name", "")).lower()
        if "alumin" in name:
            found.add("aluminium")
        elif "steel" in name:
            found.add("steel")
    return found.pop() if len(found) == 1 else None


def process_choices() -> list[tuple[str, str]]:
    """All pre-/post-process names, as (name, label)."""
    names = sorted({p for processes in load_process_defaults().values() for p in processes})
    return [(name, name.replace("_", " ").capitalize()) for name in names]


def default_process_time(name: str, material: str | None) -> float | list[float]:
    """The time range (min) of a process for a base material, from
    process_defaults.json; any material that has the process otherwise."""
    defaults = load_process_defaults()
    for key in ([material] if material in defaults else []) + list(defaults):
        params = defaults[key].get(name, {}).get("parameters", {})
        if "time_min" in params:
            low, high = params["time_min"]
            return low if low == high else [low, high]
    return 0.0


def productivity_names() -> list[str]:
    """Names of all productivity KPIs of all stations, in first-seen order."""
    names = {}
    for productivity in WeldStation.objects.values_list("productivity", flat=True):
        for kpi in productivity:
            names.setdefault(kpi["name"], None)
    return list(names)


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
        max_length=5, help_text='"low", "medium", "high" or a fraction (0-1).',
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
            value = cleaned.get(f"prod_{i}", "").strip().lower()
            if value and value not in QUALITATIVE:
                try:
                    float(value)
                except ValueError:
                    self.add_error(f"prod_{i}", 'Enter "low", "medium", "high" or a number.')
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
            value = self.cleaned_data.get(f"prod_{i}", "").strip().lower()
            if value:
                overrides.append({
                    "name": name,
                    "value": value if value in QUALITATIVE else float(value),
                    "target": station_targets.get(name, "max"),
                })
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
