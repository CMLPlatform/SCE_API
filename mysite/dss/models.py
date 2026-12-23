import uuid
from datetime import timedelta

from django.conf import settings
from django.db import models, transaction
from django.utils import timezone
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator, MaxValueValidator
from django_countries.fields import CountryField
import pandas as pd

from .mcda import McdaConfig, WeightConstraints, ranking_to_pairwise
from mysite.utils import UncertainValue, UncertainValueEncoder

POSITIVE = [MinValueValidator(0)]

# -----------------------------------
# Welding experiments and stations
# -----------------------------------

def _as_uncertain(value) -> UncertainValue:
    """Restore an UncertainValue stored as a number or [min, max]."""
    if isinstance(value, UncertainValue):
        return value
    if isinstance(value, (list, tuple)):
        return UncertainValue(*value)
    return UncertainValue(value)


def base_material(materials) -> str | None:
    """'steel' or 'aluminium' (the keys of process_defaults.json, and the
    materials of the pre-/post-process LCA data), from material names
    ([{"name": ...}, ...]); None if unknown or mixed."""
    found = set()
    for material in materials:
        name = str(material.get("name", "")).lower()
        if "alumin" in name:
            found.add("aluminium")
        if "steel" in name:
            found.add("steel")
    return found.pop() if len(found) == 1 else None


class Experiment(models.Model):
    """A laser welding trial: weld parameters and resulting quality."""
    experiment_id  = models.IntegerField(help_text="User-defined experiment number", unique=True, primary_key=True)
    weld_length    = models.FloatField("Weld length (mm)", validators=POSITIVE)
    weld_speed     = models.FloatField("Weld speed (mm/s)", validators=POSITIVE)
    country        = CountryField()
    laser_power_kw = models.FloatField("Laser power (kW)", validators=POSITIVE)
    consumables    = models.JSONField(default=list, blank=True)  # [{name, flow_rate, unit, transport_mode, transport_km}]
    materials      = models.JSONField(default=list, blank=True)  # [{name, weight, transport_mode, transport_km}]
    quality_parameters = models.JSONField(default=list, blank=True)  # [{name, value, target}]
    recommended    = models.BooleanField(default=False, help_text="Recommended by a process developer for use by key account managers.")

    NON_KPI_FIELDS = ("recommended",)

    @property
    def field_names(self):
        return [f.name for f in self._meta.fields
                if f.name != "id" and f.name not in self.NON_KPI_FIELDS]

    def __str__(self):
        return f"Experiment #{self.experiment_id}"

    def as_kpi_input(self) -> dict:
        return {field: getattr(self, field) for field in self.field_names}

    @property
    def group_key(self) -> tuple:
        """Experiments with the same key are comparable: same weld length
        and the same materials (weights ignored)."""
        names = sorted(str(m.get("name", "")) for m in self.materials)
        return (self.weld_length, tuple(names))

    @property
    def base_material(self) -> str | None:
        return base_material(self.materials)


class WeldStation(models.Model):
    """A welding station: hardware, operation and economic parameters."""
    name              = models.CharField(max_length=100, blank=True)
    country           = CountryField(blank=True, help_text="Location of the station. Sets wages and electricity data for KPI calculations.")
    max_power_kw      = models.FloatField("Maximum laser power (kW)", validators=POSITIVE)
    laser_efficiency  = models.IntegerField(
        verbose_name="Laser efficiency (%)", help_text="Conversion efficiency (energy input to laser output)",
        default=34, validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    welding_station_power_kw = models.FloatField("Welding station power (kW)", validators=POSITIVE, help_text="Average operational power consumption, excluding the laser.")
    n_operators = models.IntegerField(default=3, validators=POSITIVE, help_text="Number of operators needed during operation.")
    maintenance_costs = models.FloatField(validators=POSITIVE, help_text="(€/year)")
    capex = models.IntegerField("CAPEX", null=True, blank=True, validators=[MinValueValidator(1)], help_text="Investment and installation costs")
    operator = models.ForeignKey(
        "dpp.Company", null=True, blank=True, on_delete=models.PROTECT, related_name="weld_stations"
    )
    productivity = models.JSONField(default=list, blank=True)  # [{name, value, target}]

    KPI_FIELDS = (
        "max_power_kw", "laser_efficiency", "welding_station_power_kw",
        "n_operators", "maintenance_costs", "capex",
        "operator", "productivity",
    )

    def __str__(self):
        return self.name or f"Weld station #{self.pk}"

    def as_kpi_input(self) -> dict:
        return {field: getattr(self, field) for field in self.KPI_FIELDS}


# Used below and in the WeldingSetupSerializer
def validate_setup_power(experiment: Experiment, station: WeldStation):
    """The station's max power must exceed the experiment's laser power."""
    if station.max_power_kw <= experiment.laser_power_kw:
        raise ValidationError(
            f"Station max power ({station.max_power_kw} kW) must be above the "
            f"experiment's laser power ({experiment.laser_power_kw} kW)."
        )

def validate_cycle_time(experiment: Experiment, cycle_time: float):
    """A cycle must at least last the welding itself: weld length / weld speed (s)."""
    weld_time = experiment.weld_length / experiment.weld_speed
    if cycle_time < weld_time:
        raise ValidationError(
            {"cycle_time": f"The cycle time ({cycle_time:g} s) cannot be shorter than the "
                           f"welding time of the experiment ({weld_time:.3g} s: "
                           f"{experiment.weld_length:g} mm at {experiment.weld_speed:g} mm/s)."}
        )

class WeldingSetup(models.Model):
    """Combination of one experiment and one weld station."""
    experiment = models.ForeignKey(Experiment, on_delete=models.CASCADE, related_name="setups")
    station    = models.ForeignKey(WeldStation, on_delete=models.CASCADE, verbose_name="Welding station", related_name="setups")
    created_at = models.DateTimeField(auto_now_add=True)
    cycle_time = models.FloatField(
        null=True, blank=True, validators=[MinValueValidator(0.1)],
        help_text="Production cycle time (s). Leave empty to use experiment welding time.",
    )
    scrap_rate = models.FloatField(validators=[MinValueValidator(0), MaxValueValidator(0.99)], help_text="Fraction (0-1) of failed welds.")
    recyclability = models.CharField(max_length=6, help_text='Recyclability of the welded product. "low"/"medium"/"high" or a fraction.')  #FIXME: convert to ChoicesField with QUAL_INDICATORS
    productivity  = models.JSONField(default=list, blank=True)  # [{name, value, target}]
    preprocesses  = models.JSONField(default=list, blank=True, encoder=UncertainValueEncoder)  # [{name, time}]
    postprocesses = models.JSONField(default=list, blank=True, encoder=UncertainValueEncoder)  # [{name, time}]

    def __str__(self):
        return f"{self.experiment} on {self.station}"

    def clean(self):
        if self.experiment_id and self.station_id:  # else: a field error is reported
            validate_setup_power(self.experiment, self.station)
        if self.experiment_id and self.cycle_time is not None:
            validate_cycle_time(self.experiment, self.cycle_time)

    @property
    def effective_cycle_time(self) -> float:
        """The cycle time; when not given, the welding time of the experiment."""
        if self.cycle_time is not None:
            return self.cycle_time
        return self.experiment.weld_length / self.experiment.weld_speed

    def merged_productivity(self) -> list[dict]:
        """Productivity KPIs of the station, completed or overruled
        (by name) with those of this setup."""
        merged = {kpi["name"]: kpi for kpi in self.station.productivity}
        merged.update({kpi["name"]: kpi for kpi in self.productivity})
        return list(merged.values())

    def as_kpi_input(self) -> dict:
        """Flat dict of experiment, weld station and setup data,
        as input to calculate_experiment_kpis and build_supply_chain."""
        data = {**self.experiment.as_kpi_input(), **self.station.as_kpi_input()}
        data.update({
            "cycle_time": self.effective_cycle_time,
            "scrap_rate": self.scrap_rate,
            "recyclability": self.recyclability,
            "productivity": self.merged_productivity(),
        })
        if self.station.country:  # The station location overrules the experiment's
            data["country"] = self.station.country
        for field in ("preprocesses", "postprocesses"):
            data[field] = [
                {**step, "time": _as_uncertain(step["time"])}
                for step in getattr(self, field)
            ]
        return data


# -----------------------------------
# MCDA sessions & forms
# -----------------------------------

def _as_uncertain_values(values: dict):
    return {
        key: UncertainValue(*value) if isinstance(value, (list, tuple))
        else UncertainValue(value)
        for key, value in values.items()
    } if values is not None else None

def validate_direction(value):
    try:
        float(value)
    except ValueError:
        if value not in ["min", "max"]:
            raise ValidationError("Must be either 'min', 'max' or target value.")

def validate_number_or_range(value):
    """
    Validates that the value is either a single number or a range (min-max).
    Raises ValidationError if the format is invalid.
    """
    if not isinstance(value, str):
        raise ValidationError("Must be a string in the format 'number' or 'min,max'.")
    elif value == "":
        return

    try:  # Check for single number
        float(value)
    except ValueError:
        try:  # Check for range
            min_val, max_val = map(float, value.split(','))
            if min_val > max_val:
                raise ValidationError("'min' cannot be greater than 'max'.")
            return {'min': min_val, 'max': max_val}
        except ValueError:
            raise ValidationError("Invalid value, use 'min,max' or a number.")

class McdaSession(models.Model):
    """Ties the whole flow together. Tracks where the user is in the decision tree."""
    class Status(models.TextChoices):
        DRAFT       = "draft"        # alternatives and criteria being selected
        CALCULATING = "calculating"  # background KPI/LCA calculation running
        CALCULATED  = "calculated"   # decision matrix complete
        FAILED      = "failed"       # background calculation failed
        COMPLETE    = "complete"     # mcda() has run
        DECIDED     = "decided", "Decision made"  # PD recommended an experiment / KAM started DPP

    class Scenario(models.TextChoices):
        DETERMINISTIC   = "deterministic"
        RANDOM          = "random"
        BOUNDED         = "bounded"
        ORDERED         = "ordered"
        BOUNDED_ORDERED = "bounded_ordered"

    class Method(models.TextChoices):
        SIMPLE         = "simple"
        PROMETHEE_LIKE = "promethee_like", "PROMETHEE-like"
        PROMETHEE      = "promethee", "PROMETHEE"

    class WeightMode(models.TextChoices):
        EQUAL        = "equal"
        FLAT         = "flat"
        GROUP        = "group"
        HIERARCHICAL = "hierarchical"

    class VetoType(models.TextChoices):
        NO   = "no"
        HARD = "hard"
        SOFT = "soft"

    class Role(models.TextChoices):
        PD = "pd", "Process developer"
        KAM = "kam", "Key account manager"

    # Random ID used in links, so sessions cannot be found by counting
    token       = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    status      = models.CharField(max_length=13, choices=Status, default=Status.DRAFT)
    created_at  = models.DateTimeField(auto_now_add=True)
    role        = models.CharField(max_length=3, choices=Role, default=Role.PD, help_text="Role of the user in this session")
    user        = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, null=True, blank=True, related_name="mcda_sessions")
    progress    = models.JSONField(default=dict, blank=True)  # {done, total, message, updated}
    error_message = models.TextField(blank=True)

    # Form 1 - always present
    scenario    = models.CharField(max_length=15, choices=Scenario, null=True)
    method      = models.CharField(max_length=15, choices=Method, null=True)
    weight_mode = models.CharField(max_length=12, choices=WeightMode, null=True)
    veto_type   = models.CharField(max_length=4, choices=VetoType, null=True)

    # Form 2 - conditional; stored as JSON to handle float|tuple values
    group_weights    = models.JSONField(null=True)  # {"group_name": float | [lo, hi]}
    local_weights    = models.JSONField(null=True)  # {"group": {"criterion": float | [lo, hi]}}
    criterion_weights= models.JSONField(null=True)  # {"criterion": float | [lo, hi]}
    # Thresholds: absolute differences in the unit of the criterion (see dss.thresholds)
    thresholds       = models.JSONField(null=True)  # {"criterion": [indifference, preference]}
    veto_thresholds  = models.JSONField(null=True)  # {"criterion": veto}; no key: no veto
    penalty_factor   = models.FloatField(default=0.5)

    # Form 3 - conditional
    n_samples   = models.IntegerField(null=True)
    group_ranks = models.JSONField(default=dict)  # {"group_name": int}
    local_ranks = models.JSONField(default=dict)  # {"group_name": {"criterion": int}}
    crit_ranks  = models.JSONField(default=dict)  # {"criterion": int}

    @property
    def criteria(self):
        return self.all_criteria.filter(used=True)

    def init_criteria_n_groups(self):
        """Create all criteria and groups needed for the MCDA.
        Some criteria and all groups are pre-defined.
        """
        cost = CritGroup(session=self, name="Costs")
        sust = CritGroup(session=self, name="Sustainability")
        circ = CritGroup(session=self, name="Circularity", weight=0)
        qual = CritGroup(session=self, name="Technical quality")
        cost.save()
        sust.save()
        circ.save()
        qual.save()
        Criterion(session=self, name="Operating costs", group=cost, direction="min").save()
        Criterion(session=self, name="Process energy use", group=sust, direction="min").save()
        Criterion(session=self, name="Process carbon footprint", group=sust, direction="min").save()
        #TODO: if self.role == self.Role.KAM:
        # Add more groups and criteria
    
    def has_uncertain_values(self) -> bool:
        """Whether a used criterion has a range [min, max] for some alternative."""
        names = set(self.criteria.values_list("name", flat=True))
        return any(
            isinstance(value, (list, tuple)) and value[0] != value[1]
            for alt in self.alternatives.all()
            for name, value in alt.values.items() if name in names
        )

    def build_config(self) -> McdaConfig:
        criteria = list(self.criteria)
        criterion_names = [c.name for c in criteria]
        criterion_names.sort()

        matrix = {
            alt.name: [
                UncertainValue(*alt.values[c])
                if isinstance(alt.values[c], list)
                else UncertainValue(alt.values[c])
                for c in criterion_names
            ]
            for alt in self.alternatives.all()
        }
        groups = {
            group.name: names
            for group in self.groups.all()
            if (names := [c.name for c in group.criteria.filter(used=True)])
        }

        constraints = WeightConstraints(
            group       = _as_uncertain_values(self.group_weights),
            local       = {
                group: _as_uncertain_values(values)
                for group, values in self.local_weights.items()
            } if self.local_weights is not None else None,
            criterion   = _as_uncertain_values(self.criterion_weights),
            group_order = ranking_to_pairwise(self.group_ranks),
            criterion_order  = ranking_to_pairwise(self.crit_ranks),
        )
        if self.local_ranks:
            constraints.local_order = {
                g: ranking_to_pairwise(self.local_ranks[g])
                if g in self.local_ranks else []
                for g in groups
            }

        return McdaConfig(
            df              = pd.DataFrame.from_dict(matrix, orient='index', columns=criterion_names),
            directions      = {c.name: c.direction for c in criteria},
            scenario        = self.scenario,
            method          = self.method,
            criteria        = criterion_names,
            weight_mode     = self.weight_mode,
            groups          = groups,
            thresholds      = _as_uncertain_values(self.thresholds),
            veto_type       = self.veto_type,
            veto_thresholds = self.veto_thresholds,
            penalty_factor  = self.penalty_factor,
            n_samples       = self.n_samples,
            constraints     = constraints
        )

class DecisionMatrix(models.Model):
    """One row with performance values per alternative."""
    session = models.ForeignKey(McdaSession, on_delete=models.CASCADE,
                                related_name="alternatives")
    name = models.CharField(max_length=100)
    values = models.JSONField(default=dict)  # {"price": 100, "quality": 0.8}
    kpis = models.JSONField(default=dict, blank=True)  # All calculated KPIs, before criteria selection
    experiment = models.ForeignKey(Experiment, null=True, blank=True, on_delete=models.SET_NULL, related_name="alternatives")
    setup = models.ForeignKey(WeldingSetup, null=True, blank=True, on_delete=models.SET_NULL, related_name="alternatives")
    production_line = models.ForeignKey("dpp.ProductionLine", null=True, blank=True, on_delete=models.SET_NULL, related_name="dss_alternatives")

    def __str__(self):
        return self.name

    class Meta:
        verbose_name_plural = "Decision matrices"
        unique_together = ['session', 'name']

class CritGroup(models.Model):
    session   = models.ForeignKey(McdaSession, on_delete=models.CASCADE,
                                  related_name="groups")
    name      = models.CharField(max_length=100)
    weight    = models.CharField(max_length=10, null=True, validators=[validate_number_or_range])  # filled in during form wizard

    def __str__(self):
        return self.name

class Criterion(models.Model):
    """One row per criterion. Partially populated from the request,
    completed during the form wizard.
    """
    session  = models.ForeignKey(McdaSession, on_delete=models.CASCADE,
                                 related_name="all_criteria")
    class Source(models.TextChoices):
        KPI    = "kpi", "Calculated KPI"
        LCA    = "lca", "Life cycle assessment"
        DPP    = "dpp", "Digital product passport"
        MANUAL = "manual", "Manual entry"

    used = models.BooleanField(default=True)
    name      = models.CharField(max_length=100) # e.g. "price"
    key       = models.CharField(max_length=200, blank=True, help_text="Catalogue id")
    source    = models.CharField(max_length=6, choices=Source, default=Source.KPI)
    mandatory = models.BooleanField(default=False, help_text="A missing value must be entered by the user")
    unit      = models.CharField(max_length=30, blank=True)
    group     = models.ForeignKey(CritGroup, on_delete=models.SET_NULL, blank=True, null=True, related_name="criteria")
    direction = models.CharField(max_length=10, blank=True, validators=[validate_direction], help_text="Enter 'min', 'max' or a target value")
    weight    = models.CharField(max_length=10, blank=True, validators=[validate_number_or_range]) # filled in during form wizard

    def __str__(self):
        return f"{self.name} ({self.group})"

    class Meta:
        # To have distinct criteria in the decision matrix, they need to be unique in a session
        verbose_name_plural = "Criteria"
        unique_together = ['name', 'session']
    
    def clean(self):
        if self.direction not in ["min", "max"]:
            try:
                float(self.direction)
            except ValueError:
                raise ValidationError("The direction must be either 'min', 'max', or a numeric target value.")
    
    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

class Results(models.Model):
    """Output of mcda() calculation. Deleted LIFETIME after computing,
    to limit database size: see delete_expired()."""
    LIFETIME = timedelta(days=5)

    session = models.OneToOneField(
        McdaSession, on_delete=models.CASCADE, primary_key=True, related_name='results'
    )
    title = models.CharField(max_length=255)
    sections = models.JSONField(default=list)
    computed_at = models.DateTimeField(default=timezone.now, db_index=True)

    def __str__(self):
        return f"Results for {self.title}"

    class Meta:
        verbose_name = "Results set"

    @property
    def expires_at(self):
        return self.computed_at + self.LIFETIME

    @classmethod
    def delete_expired(cls) -> int:
        """Delete Results (and their plots) older than LIFETIME. Their sessions
        go back to CALCULATED (also when DECIDED), so the user can run the
        MCDA again.
        Returns the number of deleted Results."""
        expired = cls.objects.filter(computed_at__lt=timezone.now() - cls.LIFETIME)
        with transaction.atomic():
            McdaSession.objects.filter(
                results__in=expired,
                status__in=(McdaSession.Status.COMPLETE, McdaSession.Status.DECIDED),
            ).update(status=McdaSession.Status.CALCULATED)
            _, per_model = expired.delete()
        return per_model.get(cls._meta.label, 0)


class ResultPlot(models.Model):
    """One figure of a Results, as SVG text."""
    results = models.ForeignKey(Results, on_delete=models.CASCADE, related_name='plot_set')
    name = models.CharField(max_length=100)
    svg = models.TextField()

    class Meta:
        ordering = ['pk']  # order in which mcda() made them
        unique_together = ('results', 'name')

    def __str__(self):
        return f"{self.name} ({self.results})"


class DppDefaults(models.Model):
    """Per-user default metadata to prefill a dpp.Publisher."""
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="dpp_defaults")
    issuer = models.ForeignKey("dpp.Organization", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    reo = models.ForeignKey("dpp.Company", null=True, blank=True, on_delete=models.SET_NULL, related_name="+", verbose_name="Responsible economic operator")
    gtin = models.CharField(max_length=13, blank=True, verbose_name="GTIN")
    version = models.CharField(max_length=10, default="1.0")
    language = models.CharField(max_length=20, default="EN")
    access_link_base = models.URLField(max_length=200, blank=True)
    access_policy = models.URLField(max_length=200, blank=True)
    access_log_enabled = models.BooleanField(default=True)
    verification_type = models.SmallIntegerField(default=0)
    credential_format = models.CharField(max_length=50, blank=True)
    storage_location = models.SmallIntegerField(default=0)
    audit_trail_mechanism = models.SmallIntegerField(default=0)
    update_interval = models.CharField(max_length=2, default="-")

    # Fields shared with dpp.Publisher, copied in both directions
    PUBLISHER_FIELDS = (
        "issuer", "reo", "gtin", "version", "language", "access_link_base",
        "access_policy", "access_log_enabled", "verification_type",
        "credential_format", "storage_location", "audit_trail_mechanism",
        "update_interval",
    )

    class Meta:
        verbose_name_plural = "DPP defaults"

    def __str__(self):
        return f"DPP defaults of {self.user}"

    def as_initial(self) -> dict:
        """Values to prefill a Publisher form (empty values left out)."""
        return {
            f: getattr(self, f) for f in self.PUBLISHER_FIELDS
            if getattr(self, f) not in (None, "")
        }

    def update_from(self, publisher) -> None:
        for f in self.PUBLISHER_FIELDS:
            setattr(self, f, getattr(publisher, f))
        self.save()


class McdaDefaults(models.Model):
    """Per-user MCDA settings of the last saved preferences (UI step 4),
    offered again in the user's next decision sessions."""
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="mcda_defaults")
    values = models.JSONField(default=dict, blank=True)  # {McdaSession field: value}
    updated_at = models.DateTimeField(auto_now=True)

    # McdaSession fields that are copied. Not the thresholds: they are
    # differences in the units of the values, which differ per session.
    SETTINGS_FIELDS = (
        "scenario", "method", "weight_mode", "veto_type",
        "group_weights", "local_weights", "criterion_weights", "penalty_factor",
        "n_samples", "group_ranks", "local_ranks", "crit_ranks",
    )

    class Meta:
        verbose_name_plural = "MCDA defaults"

    def __str__(self):
        return f"MCDA defaults of {self.user}"

    def get(self, name: str, default=None):
        value = self.values.get(name)
        return default if value is None else value

    def update_from(self, session: "McdaSession", fields=SETTINGS_FIELDS) -> None:
        """Copy `fields` of `session`; the other settings are kept."""
        self.values = {**self.values, **{f: getattr(session, f) for f in fields}}
        self.save()
