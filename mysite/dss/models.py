import uuid

from django.db import models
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

    @property
    def field_names(self):
        return [ f.name for f in self._meta.fields if f.name != "id"]

    def __str__(self):
        return f"Experiment #{self.experiment_id}"

    def as_kpi_input(self) -> dict:
        return {field: getattr(self, field) for field in self.field_names}


class WeldStation(models.Model):
    """A welding station: hardware, operation and economic parameters."""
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
        return f"Weld station #{self.pk}"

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

class WeldingSetup(models.Model):
    """Combination of one experiment and one weld station."""
    experiment = models.ForeignKey(Experiment, on_delete=models.CASCADE, related_name="setups")
    station    = models.ForeignKey(WeldStation, on_delete=models.CASCADE, verbose_name="Welding station", related_name="setups")
    created_at = models.DateTimeField(auto_now_add=True)
    cycle_time = models.FloatField(validators=[MinValueValidator(0.1)])
    scrap_rate = models.FloatField(validators=[MinValueValidator(0), MaxValueValidator(0.99)], help_text="Fraction (0-1) of failed welds.")
    recyclability = models.CharField(max_length=6, help_text='Recyclability of the welded product. "low"/"medium"/"high" or a fraction.')  #FIXME: convert to ChoicesField with QUAL_INDICATORS
    productivity  = models.JSONField(default=list, blank=True)  # [{name, value, target}]
    preprocesses  = models.JSONField(default=list, blank=True, encoder=UncertainValueEncoder)  # [{name, time}]
    postprocesses = models.JSONField(default=list, blank=True, encoder=UncertainValueEncoder)  # [{name, time}]

    def __str__(self):
        return f"{self.experiment} on {self.station}"

    def clean(self):
        validate_setup_power(self.experiment, self.station)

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
            "cycle_time": self.cycle_time,
            "scrap_rate": self.scrap_rate,
            "recyclability": self.recyclability,
            "productivity": self.merged_productivity(),
        })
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
        PENDING     = "pending"      # request received, forms not started
        IN_PROGRESS = "in_progress"  # user is in the form wizard
        COMPLETE    = "complete"     # mcda() has run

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

    # Random ID used in links, so sessions cannot be found by counting
    token       = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    status      = models.CharField(max_length=11, choices=Status, default=Status.PENDING)
    created_at  = models.DateTimeField(auto_now_add=True)
    user_type   = models.CharField(max_length=3, choices={"pd": "Process developer", "kam": "Key account manager"}, null=True)

    # Form 1 - always present
    scenario    = models.CharField(max_length=15, choices=Scenario, null=True)
    method      = models.CharField(max_length=15, choices=Method, null=True)
    weight_mode = models.CharField(max_length=12, choices=WeightMode, null=True)
    veto_type   = models.CharField(max_length=4, choices=VetoType, null=True)

    # Form 2 - conditional; stored as JSON to handle float|tuple values
    group_weights    = models.JSONField(null=True)  # {"group_name": float | [lo, hi]}
    local_weights    = models.JSONField(null=True)  # {"group": {"criterion": float | [lo, hi]}}
    criterion_weights= models.JSONField(null=True)  # {"criterion": float | [lo, hi]}
    thresholds       = models.JSONField(null=True)  # {"criterion": float | [lo, hi]}
    veto_thresholds  = models.JSONField(null=True)  # {"criterion": float}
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
        #TODO: if self.user_type == self.UserType.KAM:
        # Add more groups and criteria
    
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
            group.name: [c.name for c in group.criteria.all()]
            for group in self.groups.all()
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
    name = models.CharField(max_length=40)
    values = models.JSONField()  # {"price": 100, "quality": 0.8}

    class Meta:
        unique_together = ['session', 'name']

class CritGroup(models.Model):
    session   = models.ForeignKey(McdaSession, on_delete=models.CASCADE,
                                  related_name="groups")
    name      = models.CharField(max_length=40)
    weight    = models.CharField(max_length=10, null=True, validators=[validate_number_or_range])  # filled in during form wizard

    def __str__(self):
        return self.name

class Criterion(models.Model):
    """One row per criterion. Partially populated from the request,
    completed during the form wizard.
    """
    session  = models.ForeignKey(McdaSession, on_delete=models.CASCADE,
                                 related_name="all_criteria")
    used = models.BooleanField(default=True)
    name      = models.CharField(max_length=40) # e.g. "price"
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
    session = models.OneToOneField(
        McdaSession, on_delete=models.CASCADE, primary_key=True, related_name='results'
    )
    title = models.CharField(max_length=255)
    plots = models.JSONField(default=dict)
    sections = models.JSONField(default=list)

    def __str__(self):
        return f"Results for {self.title}"
