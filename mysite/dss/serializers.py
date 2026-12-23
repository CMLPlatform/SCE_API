import csv
import json
from functools import lru_cache

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.serializers import ValidationError
from .models import (  # McdaSession for choices lists
    McdaSession, Experiment, WeldStation, WeldingSetup, validate_cycle_time, validate_setup_power,
)
from dpp.models import Company, Transport
from api.serializers import CompanySerializer

from mysite.utils import UncertainValue

PROCESS_PATH = settings.DATA_DIR / "process_defaults.json"
MATERIAL_PATH = settings.DATA_DIR / "material_data.csv"

@lru_cache(maxsize=1)
def load_process_defaults() -> dict:
    with open(PROCESS_PATH, encoding="utf-8") as f:
        return json.load(f)

@lru_cache(maxsize=1)
def load_material_choices() -> tuple[str, ...]:
    with open(MATERIAL_PATH, encoding="utf-8", newline="") as f:
        return tuple(row["material"] for row in csv.DictReader(f))

PROCESS_NAMES = set(
    process
    for material in load_process_defaults().values()
    for process in material
)

# Validation helpers

QUAL_INDICATORS = {'high', 'medium', 'low'}

def _validate_uncertain(v, positive: bool=False) -> UncertainValue:
    """
    Positive float or [lo, hi] with 0 ≤ lo ≤ hi.
    Used for measurements, weights, thresholds.
    """
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        result = UncertainValue(v)
    elif isinstance(v, (list, tuple)) and len(v) == 2:
        result = UncertainValue(float(v[0]), float(v[1]))
    else:
        raise ValueError("Must be a number or a (min, max) pair.")

    if positive and result.min < 0:
        raise ValueError("Value(s) must be positive.")
    if result.is_uncertain and result.min > result.max:
            raise ValueError(f"First must be ≤ second value: {result}.")
    return result


def validate_threshold(v) -> UncertainValue:
    """A threshold (>= 0, in the unit of the criterion), or a [q, p] pair."""
    return _validate_uncertain(v, positive=True)

@extend_schema_field({
    "oneOf": [
        {"type": "number", "minimum": 0},
        {"type": "array", "items": {"type": "number", "minimum": 0},
         "minItems": 2, "maxItems": 2},
    ],
    "description": "A single value, or a [min, max] range.",
})
class RangeField(serializers.Field):
    """Field accepting both a single number and a range (min, max)"""
    def to_internal_value(self, value):
        try:
            return _validate_uncertain(value, positive=True)
        except (TypeError, ValueError) as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def to_representation(self, value):
        """Number if certain, else [min, max] (also for stored JSON values)."""
        if isinstance(value, UncertainValue):
            return [value.min, value.max] if value.is_uncertain else value.min
        return value


# Serializers for input data (API requests)
class FlowSerializer(serializers.Serializer):
    name = serializers.ChoiceField(choices=load_material_choices())
    transport_mode = serializers.ChoiceField(choices=Transport.VEHICLES, default='NA')
    transport_km = serializers.IntegerField(min_value=1, max_value=40000)

class ConsumableSerializer(FlowSerializer):
    flowRate = serializers.FloatField(min_value=0, source="flow_rate")
    unit = serializers.CharField()

class WeldMaterialSerializer(FlowSerializer):
    weight = serializers.FloatField(min_value=0)

class PrePostProcessSerializer(serializers.Serializer):
    name = serializers.ChoiceField(choices=PROCESS_NAMES)
    time = RangeField()

class PrePostListSerializer(serializers.ListSerializer):
    child = PrePostProcessSerializer()

class SupplyChainRequestSerializer(serializers.Serializer):
    weldLength = serializers.FloatField(min_value=0, source="weld_length")
    weldSpeed = serializers.FloatField(min_value=0, source="weld_speed")
    country = serializers.CharField()
    laserPowerkW = serializers.FloatField(min_value=0, source="laser_power_kw")
    laserEfficiency = serializers.IntegerField(
        min_value=0, max_value=100, default=34, source="laser_efficiency"
    )
    weldingStationPowerkW = serializers.FloatField(
        min_value=0, source="welding_station_power_kw"
    )
    materials = WeldMaterialSerializer(many=True)
    consumables = ConsumableSerializer(many=True)
    preprocesses = PrePostListSerializer(required=False, default=list)
    postprocesses = PrePostListSerializer(required=False, default=list)

class KpiSerializer(serializers.Serializer):
    name = serializers.CharField()
    value = serializers.CharField()
    target = serializers.CharField()  # Can be "min", "max", or a float value
    unit = serializers.CharField(required=False, allow_blank=True)

    def validate_value(self, value):
        """Value is either a number or a qualitative indicator.
        Convert any numbers to float.
        """
        try:  # Try to convert to float first
            return float(value)
        except (ValueError, TypeError):
            # Check if it's a valid qualitative indicator
            if isinstance(value, str) and value.lower() in QUAL_INDICATORS:
                return value.lower()

        raise ValidationError(
            "Value must be 'high', 'medium', 'low', or a number."
        )
    
    def validate_target(self, value):
        """Value must be min, max, or a number."""
        target = str(value).strip()
        if target not in ["min", "max"]:
            try:
                return float(target)
            except (ValueError, TypeError):
                raise ValidationError(f"Target not recognized: {target}")
        return target

class ExperimentSerializer(serializers.ModelSerializer):
    """Experiment input with camelCase keys; validated_data is snake_case."""
    experimentId = serializers.IntegerField(source="experiment_id")
    weldLength = serializers.FloatField(min_value=0, source="weld_length")
    weldSpeed = serializers.FloatField(min_value=0, source="weld_speed")
    country = serializers.CharField(max_length=50)
    laserPowerkW = serializers.FloatField(min_value=0, source="laser_power_kw")
    consumables = serializers.ListField(child=ConsumableSerializer())
    materials = serializers.ListField(child=WeldMaterialSerializer(), required=False, default=list)
    qualityParameters = serializers.ListField(
        child=KpiSerializer(), source="quality_parameters"
    )

    class Meta:
        model = Experiment
        fields = [
            "experimentId", "weldLength", "weldSpeed", "country",
            "laserPowerkW", "consumables", "materials", "qualityParameters",
        ]

class ExperimentComparisonSerializer(serializers.ListSerializer):
    child = ExperimentSerializer()

    def validate(self, data):
        """
        Validate that all experiments in the list have the same set of quality parameter names.
        """
        if not data:
            return data

        # Collect all quality parameter names from the first experiment
        first_experiment = data[0]
        first_kpis = {
            qp['name'] for qp in first_experiment['quality_parameters']
        }

        # Check all other experiments
        for experiment in data[1:]:
            current_kpis = {
                qp['name'] for qp in experiment['quality_parameters']
            }
            if current_kpis != first_kpis:
                raise ValidationError(
                    f"Experiment {experiment['experiment_id']} has different "
                    "quality parameters than the first experiment. Expected: "
                    f"{first_kpis}, Got: {current_kpis}"
                )

        # Check ID uniqueness
        ids = set([exp["experiment_id"] for exp in data])
        if len(ids) != len(data):
            raise ValidationError("Duplicate experiment IDs found")

        return data

class WeldStationSerializer(serializers.ModelSerializer):
    """Weld station input with camelCase keys; validated_data is snake_case."""
    name = serializers.CharField(max_length=100, required=False, allow_blank=True)
    country = serializers.CharField(max_length=50, required=False, allow_blank=True)
    maxPowerkW = serializers.FloatField(min_value=0, source="max_power_kw")
    laserEfficiency = serializers.IntegerField(
        min_value=0, max_value=100, default=34, source="laser_efficiency"
    )
    weldingStationPowerkW = serializers.FloatField(
        min_value=0, source="welding_station_power_kw"
    )
    nOperators = serializers.IntegerField(min_value=0, default=3, source="n_operators")
    maintenanceCosts = serializers.FloatField(min_value=0, source="maintenance_costs")
    capex = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    operator = CompanySerializer(required=False, allow_null=True)
    productivity = serializers.ListField(child=KpiSerializer(), required=False, default=list)

    class Meta:
        model = WeldStation
        fields = [
            "id", "name", "country", "maxPowerkW", "laserEfficiency",
            "weldingStationPowerkW", "nOperators", "maintenanceCosts", "capex",
            "operator", "productivity",
        ]

    def create(self, validated_data):
        operator = validated_data.pop("operator", None)
        if operator:
            validated_data["operator"] = Company.objects.create(
                name=operator["name"],
                address=operator.get("address", ""),
                country=operator["country"],
                contact_email=operator.get("contact_email", ""),
                website=operator.get("website", ""),
                vat_number=operator.get("vat_number", ""),
            )
        return super().create(validated_data)

class WeldingSetupSerializer(serializers.ModelSerializer):
    """Combines a saved experiment and a saved weld station by ID,
    with the operation data of this combination.
    productivity completes or overrules (by name) the station's productivity."""
    cycleTime = serializers.FloatField(
        min_value=0.1, source="cycle_time", required=False, allow_null=True, default=None,
        help_text="Cycle time (s). Omit to use experiment welding time.")
    scrapRate = serializers.FloatField(min_value=0, max_value=0.99, source="scrap_rate")
    recyclability = serializers.CharField(max_length=6)
    productivity = serializers.ListField(child=KpiSerializer(), required=False, default=list)
    preprocesses = serializers.ListField(child=PrePostProcessSerializer(), required=False, default=list)
    postprocesses = serializers.ListField(child=PrePostProcessSerializer(), required=False, default=list)

    class Meta:
        model = WeldingSetup
        fields = [
            "id", "experiment", "station", "cycleTime", "scrapRate",
            "recyclability", "productivity", "preprocesses", "postprocesses",
        ]

    def validate_recyclability(self, value):
        """Recyclability must be 0<=R<=1 or a qualitative indicator.
        Stored as text: the indicator, or the fraction as a string."""
        try:  # Try to convert to float first
            r = float(value)
        except (ValueError, TypeError):
            # Check if it's a valid qualitative indicator
            if isinstance(value, str) and value.lower() in QUAL_INDICATORS:
                return value.lower()
        else:
            if (r < 0) or (r > 1):
                raise ValidationError("Recycability must be a fraction (0-1)")
            return str(r)

        raise ValidationError(
            "Value must be 'high', 'medium', 'low', or a number."
        )

    def validate(self, data):
        validate_setup_power(data["experiment"], data["station"])
        try:
            if data.get("cycle_time") is not None:
                validate_cycle_time(data["experiment"], data["cycle_time"])
        except DjangoValidationError as e:  # cycle_time -> cycleTime
            raise ValidationError({"cycleTime": e.messages}) from e
        return data

class WeldingSetupComparisonSerializer(serializers.ListSerializer):
    child = WeldingSetupSerializer()

class McdaRequestSerializer(serializers.Serializer):
    decision_matrix = serializers.DictField()  # {"alternative": {"criterion": value|(min, max)},}
    directions = serializers.DictField()  # {"criterion": "min"|"max"|value}

    scenario = serializers.ChoiceField(choices=McdaSession.Scenario.choices)
    method = serializers.ChoiceField(
        choices=McdaSession.Method.choices, default=McdaSession.Method.choices[0]
    )
    weight_mode = serializers.ChoiceField(
        choices=McdaSession.WeightMode.choices, default=McdaSession.WeightMode.choices[0]
    )

    groups = serializers.DictField(required=False)  # {"group": ["criterion",]}
    group_weights = serializers.DictField(required=False)  # {"group": weight|(min, max)}
    local_weights = serializers.DictField(required=False)  # {"group": {"criterion": weight|(min, max)}}
    crit_weights = serializers.DictField(required=False)   # {"criterion": weight|(min, max)}

    # Promethee parameters: {"criterion": (q, p)} or {"criterion": q}, where q=indifference, p=preference.
    # Thresholds are absolute differences, in the unit of the criterion.
    thresholds = serializers.DictField(required=False)
    veto_type = serializers.ChoiceField(choices=McdaSession.VetoType.choices, default="no")
    veto_thresholds = serializers.DictField(required=False)  # {"criterion": difference}, like thresholds
    penalty_factor = serializers.FloatField(min_value=0, max_value=1, default=0.5)  # used if veto_type=="soft"

    n_samples = serializers.IntegerField(min_value=1, required=False)
    alpha = serializers.FloatField(min_value=0, required=False)
    alpha_group = serializers.FloatField(min_value=0, required=False)
    alpha_local = serializers.FloatField(min_value=0, required=False)
    group_ranks = serializers.DictField(required=False)  # {"group": rank}
    local_ranks = serializers.DictField(required=False)  # {"group": {"criterion": rank}}
    crit_ranks  = serializers.DictField(required=False)  # {"criterion": rank}

    # Validators for specific fields

    def validate_decision_matrix(self, value):
        for alt, criteria in value.items():
            if not isinstance(criteria, dict):
                raise ValidationError(
                    f"'{alt}': expected a dict of {{criterion: value}}."
                )
            for crit, v in criteria.items():
                try:
                    value[alt][crit] = _validate_uncertain(v)
                except (ValueError, TypeError) as e:
                    raise ValidationError(f"['{alt}']['{crit}']: {e}")
        return value

    def validate_directions(self, value):
        for crit, v in value.items():
            if v in ("min", "max"):
                continue
            try:
                value[crit] = float(v)
            except (ValueError, TypeError):
                raise ValidationError(
                    f"['{crit}']: must be 'min', 'max', or a numeric target value."
                )
        return value

    def validate_groups(self, value):
        for group, criteria in value.items():
            if not isinstance(criteria, list):
                raise ValidationError(
                    f"['{group}']: expected a list of criterion names."
                )
            for i, c in enumerate(criteria):
                if not isinstance(c, str):
                    raise ValidationError(
                        f"['{group}'][{i}]: criterion name must be a string."
                    )
        return value

    def validate_group_weights(self, value):
        for group, v in value.items():
            try:
                value[group] = _validate_uncertain(v, True)
            except (ValueError, TypeError) as e:
                raise ValidationError(f"['{group}']: {e}")
        return value

    def validate_local_weights(self, value):
        for group, criteria in value.items():
            if not isinstance(criteria, dict):
                raise ValidationError(
                    f"['{group}']: expected a dict of {{criterion: weight}}."
                )
            for crit, v in criteria.items():
                try:
                    value[group][crit] = _validate_uncertain(v, True)
                except (ValueError, TypeError) as e:
                    raise ValidationError(f"['{group}']['{crit}']: {e}")
        return value

    def validate_crit_weights(self, value):
        for crit, v in value.items():
            try:
                value[crit] = _validate_uncertain(v, True)
            except (ValueError, TypeError) as e:
                raise ValidationError(f"['{crit}']: {e}")
        return value

    def validate_thresholds(self, value):
        for crit, v in value.items():
            try:
                value[crit] = validate_threshold(v)
            except (ValueError, TypeError) as e:
                raise ValidationError(f"['{crit}']: {e}")
        return value

    def validate_veto_thresholds(self, value):
        for crit, v in value.items():
            try:
                fv = float(v)
                if fv < 0:
                    raise ValueError("Veto threshold must be positive.")
                value[crit] = fv
            except (ValueError, TypeError) as e:
                raise ValidationError(f"['{crit}']: {e}")
        return value

    def _validate_rank_dict(self, value: dict, field_name: str):
        """Shared logic for rank dicts, containing positive integers."""
        for key, v in value.items():
            try:
                iv = int(v)
                if iv < 1:
                    raise ValueError("Rank must be ≥ 1.")
                value[key] = iv
            except (ValueError, TypeError) as e:
                raise ValidationError(f"{field_name}['{key}']: {e}")
        return value

    def validate_group_ranks(self, value):
        return self._validate_rank_dict(value, "group_ranks")

    def validate_crit_ranks(self, value):
        return self._validate_rank_dict(value, "crit_ranks")

    def validate_local_ranks(self, value):
        for group, criteria in value.items():
            if not isinstance(criteria, dict):
                raise ValidationError(
                    f"local_ranks['{group}']: expected a dict of {{criterion: rank}}."
                )
            value[group] = self._validate_rank_dict(criteria, "local_ranks")
        return value

    def validate(self, data):
        # Check that criteria in decision_matrix are in directions
        matrix_criteria = set(
            criterion
            for values in data["decision_matrix"].values()
            for criterion in values.keys()
        )
        direction_criteria = set(data["directions"].keys())
        missing = matrix_criteria - direction_criteria
        if missing:
            raise ValidationError(
                "Criteria found in matrix but missing from 'directions':"
                f"{missing}"
            )
        # Check direction values
        for dir in data["directions"].values():
            if not isinstance(dir, (str, int, float)):
                raise ValidationError(f"Wrong data in directions: {dir}")
            elif isinstance(dir, str) and dir not in ["min", "max"]:
                raise ValidationError(f"Expected 'min' or 'max', received: {dir}")
        # crit_weights, thresholds, veto_thresholds, crit_ranks: criteria must be known
        for field in ("crit_weights", "thresholds", "veto_thresholds", "crit_ranks"):
            if field in data:
                unknown = set(data[field].keys()) - direction_criteria
                if unknown:
                    raise ValidationError({field: f"Unknown criteria: {unknown}."})

        if data.get("groups"):
            # Check that groups are defined consistently
            for field in ["group_weights", "local_weights", "group_ranks", "local_ranks"]:
                if dic := data.get(field):
                    missing = set(data["groups"].keys()) - set(dic.keys())
                    if missing:
                        raise ValidationError(
                            {field: f"Unrecognized groups: {missing}"}
                        )
            # All criteria must belong to a group
            grouped_criteria = set()
            for group in data["groups"].values():
                grouped_criteria.update(group)
            missing = matrix_criteria - grouped_criteria
            if missing:
                raise ValidationError(
                    f"Criteria missing from groups: {missing}"
                )
        # Hierarchical weighting requires group weights. Groups are optional:
        # McdaCalculationView falls back to its DEFAULT_GROUPS.
        if data["weight_mode"] == "hierarchical" and not data.get("group_weights"):
            raise ValidationError(
                "Hierarchical weighting requires 'group_weights'."
            )
        # Each group must have a weight; they must sum to 1
        if data.get("group_weights"):
            missing = set(data.get("groups", {}).keys()) - set(data["group_weights"].keys())
            if missing:
                raise ValidationError(
                    f"Groups missing from group_weights: {missing}"
                )
            total = sum(weight.mean for weight in data["group_weights"].values())
            if abs(1 - total) > 1e-6:
                raise ValidationError(
                    f"Sum of group weights should be 1, it is {total}"
                )
        # Check the input threshold shape before field validation normalizes it.
        if (
            data["method"] == McdaSession.Method.PROMETHEE
            and data.get("thresholds")
        ):
            for threshold in self.initial_data.get("thresholds", {}).values():
                if not isinstance(threshold, (tuple, list)) or len(threshold) != 2:
                    raise ValidationError(
                        f"Expected threshold as (q, p), received: {threshold}"
                    )
        elif (
            data["method"] == McdaSession.Method.PROMETHEE_LIKE
            and data.get("thresholds")
        ):
            for th in data["thresholds"].values():
                if th.is_uncertain:
                    raise ValidationError(
                        f"Expected threshold as number, received: {th}"
                    )
        # When veto is used, veto_thresholds must be specified
        if data["veto_type"] != "no" and not data.get("veto_thresholds"):
            raise ValidationError(
                "veto_thresholds must be provided when veto is used."
            )
        
        return data
