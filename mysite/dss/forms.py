from django import forms
from django.forms import inlineformset_factory
from .catalogue import PRODUCTIVITY_PREFIX, entries_by_key, is_yes_no, missing_cells
from .kpi_calc import qual_to_val
from .thresholds import BINARY, QUALITATIVE, QUALITATIVE_VALUES, criterion_kinds
from .models import McdaSession, DecisionMatrix


# ------------------------------------------------------------------
# Custom fields                                                     
# ------------------------------------------------------------------

class WeightField(forms.Field):
    """
    Accepts a single positive float ("0.5") or a range ("0.2, 0.8").
    Returns float | tuple[float, float].
    """
    widget = forms.TextInput(attrs={"placeholder": "e.g. 0.5 or 0.2, 0.8"})

    def to_python(self, value):
        if not value or value.strip() == "":
            return 0

        if "," in value:
            parts = value.split(",")
            if len(parts) != 2:
                raise forms.ValidationError("Range must be exactly two values.")
            try:
                lo, hi = float(parts[0].strip()), float(parts[1].strip())
            except ValueError:
                raise forms.ValidationError("Range values must be numbers.")
            if lo < 0 or hi < 0:
                raise forms.ValidationError("Values must be positive.")
            if lo > hi:
                raise forms.ValidationError("min must be ≤ max.")
            return (lo, hi)

        try:
            v = float(value)
        except ValueError:
            raise forms.ValidationError("Must be a positive number or range 'min, max'.")
        if v < 0:
            raise forms.ValidationError("Value must be positive.")
        return v

    def prepare_value(self, value):
        if isinstance(value, (list, tuple)):
            return ", ".join(f"{v:g}" for v in value)
        return value


class PositiveFloatField(forms.FloatField):
    def clean(self, value):
        value = super().clean(value)
        if value is None:
            return 0
        if value < 0:
            raise forms.ValidationError("Value must be positive.")
        return value


class ThresholdField(forms.FloatField):
    """A threshold: a difference >= 0, in the unit of the criterion.
    Empty gives None."""
    def __init__(self, **kwargs):
        kwargs.setdefault("min_value", 0)
        kwargs.setdefault("required", False)
        super().__init__(**kwargs)


def qualitative_veto_field(**kwargs) -> forms.TypedChoiceField:
    """The veto of a qualitative criterion: one or two levels worse, or none."""
    return forms.TypedChoiceField(
        choices=[("", "No veto"), ("0.5", "0.5: one level worse"), ("1.0", "1: low against high")],
        coerce=float, empty_value=None, required=False, **kwargs,
    )


def check_threshold_order(form, names: list[tuple[str, str]]) -> None:
    """Add errors where thresholds decrease: names are (label, field name)
    in increasing order, e.g. indifference <= preference <= veto."""
    lower = None  # (label, value) of the largest threshold so far
    for label, name in names:
        value = form.cleaned_data.get(name)
        if value is None or name not in form.fields:
            continue
        if lower is not None and value < lower[1]:
            form.add_error(name, f"Must be at least the {lower[0]} threshold ({lower[1]:g}).")
        else:
            lower = (label, value)


def save_thresholds(session, values: dict) -> None:
    """Save {criterion name: {q, p, v}} (only the keys given are changed)
    as session.thresholds ([q, p]) and session.veto_thresholds (v; None:
    no veto)."""
    thresholds = dict(session.thresholds or {})
    vetoes = dict(session.veto_thresholds or {})
    for name, given in values.items():
        old = thresholds.get(name)
        old_q, old_p = (old[0], old[-1]) if isinstance(old, (list, tuple)) else (old or 0.0, old or 0.0)
        q = given.get("q", old_q)
        q = 0.0 if q is None else q
        p = given.get("p", old_p)
        p = q if p is None else max(p, q)
        thresholds[name] = [q, p]
        if "v" in given:
            if given["v"] is None:
                vetoes.pop(name, None)
            else:
                vetoes[name] = given["v"]
    session.thresholds, session.veto_thresholds = thresholds, vetoes


class ThresholdSlidersForm(forms.Form):
    """Step 3: the thresholds of each criterion, set with sliders in the
    performance matrix. Fields per criterion pk: indifference_<pk> and
    preference_<pk> (quantitative), veto_<pk> (quantitative: empty = no
    veto; qualitative: 0.5 or 1). Binary criteria have none."""

    def __init__(self, session: McdaSession, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.session = session
        kinds = criterion_kinds(session)
        self.criteria = []
        for criterion in session.criteria:
            kind = kinds[criterion.name]
            if kind == BINARY:
                continue
            self.criteria.append((criterion, kind))
            pk = criterion.pk
            if kind == QUALITATIVE:
                self.fields[f"veto_{pk}"] = qualitative_veto_field(label=criterion.name)
            else:
                self.fields[f"indifference_{pk}"] = ThresholdField(label=f"{criterion.name}: indifference")
                self.fields[f"preference_{pk}"] = ThresholdField(label=f"{criterion.name}: preference")
                self.fields[f"veto_{pk}"] = ThresholdField(label=f"{criterion.name}: veto")

    def clean(self):
        cleaned = super().clean()
        for criterion, _ in self.criteria:
            check_threshold_order(self, [
                (kind, f"{kind}_{criterion.pk}") for kind in ("indifference", "preference", "veto")
            ])
        return cleaned

    def save(self) -> None:
        values = {}
        for criterion, kind in self.criteria:
            d, pk = self.cleaned_data, criterion.pk
            if kind == QUALITATIVE:
                values[criterion.name] = {"q": 0.0, "p": 0.0, "v": d.get(f"veto_{pk}")}
            else:
                values[criterion.name] = {
                    "q": d.get(f"indifference_{pk}"), "p": d.get(f"preference_{pk}"),
                    "v": d.get(f"veto_{pk}"),
                }
        save_thresholds(self.session, values)
        self.session.save(update_fields=["thresholds", "veto_thresholds"])


class OrderingEntryField(forms.Field):
    """
    Represents a single ordering constraint: "A > B, 0.8"
    Returns tuple[str, str, float].
    Rendered as a set of rows via OrderingWidget (see below).
    """
    def to_python(self, value):
        if not value:
            return None
        try:
            parts = [p.strip() for p in value.split(",")]
            if len(parts) != 3:
                raise ValueError
            a, b, intensity = parts[0], parts[1], float(parts[2])
            if intensity < 0:
                raise forms.ValidationError("Strength must be positive.")
            return (a, b, intensity)
        except ValueError:
            raise forms.ValidationError("Format must be 'A, B, intensity'.")

def used_group_names(session: McdaSession) -> list[str]:
    """Names of the session's groups that hold at least one used criterion."""
    return list(
        session.groups.filter(criteria__used=True).distinct()
        .order_by("pk").values_list("name", flat=True)
    )




class ValueField(forms.Field):
    """A number ("0.5") or an uncertain range ("0.2, 0.8").
    Returns float | [float, float]."""
    widget = forms.TextInput(attrs={"placeholder": "e.g. 0.5 or 0.2, 0.8"})

    def to_python(self, value):
        if value in (None, "") or (isinstance(value, str) and not value.strip()):
            return None
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, (list, tuple)):
            value = ", ".join(str(v) for v in value)
        parts = [part.strip() for part in str(value).split(",")]
        try:
            numbers = [float(part) for part in parts]
        except ValueError:
            raise forms.ValidationError("Enter a number, or a range 'min, max'.")
        if len(numbers) == 1:
            return numbers[0]
        if len(numbers) != 2:
            raise forms.ValidationError("A range must be exactly two values.")
        if numbers[0] > numbers[1]:
            raise forms.ValidationError("min must be ≤ max.")
        return numbers

    def prepare_value(self, value):
        if isinstance(value, (list, tuple)):
            return ", ".join(f"{v:g}" for v in value)
        return value


class QualitativeValueField(ValueField):
    """A ValueField that also takes "low", "medium" or "high", stored as
    0, 0.5 or 1, as the calculation does with a station's productivity KPIs."""
    widget = forms.TextInput(attrs={"placeholder": "low, medium, high or a number",
                                    "list": "qualitative-options"})

    def to_python(self, value):
        if isinstance(value, str) and value.strip().lower() in QUALITATIVE_VALUES:
            return float(qual_to_val(value.strip()))
        return super().to_python(value)


# ------------------------------------------------------------------
# UI step 3: values that the calculation cannot provide, entered in the
# performance matrix
# ------------------------------------------------------------------

class MissingValuesForm(forms.Form):
    """One field per (criterion, alternative) pair the user must fill in:
    manual criteria, and quality or productivity parameters that some
    experiments or setups lack. Binary criteria get a yes/no choice.
    With `criterion`, only the fields of that criterion (one matrix row)."""
    BINARY_CHOICES = [("", "—"), ("1", "Present"), ("0", "Missing")]
    BOOLEAN_CHOICES = [("", "—"), ("1", "Yes"), ("0", "No")]

    def __init__(self, session: McdaSession, *args, criterion=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.session = session
        self.alternatives = list(session.alternatives.order_by("pk"))
        catalogue = entries_by_key(session.role, self.alternatives)
        rows = {}
        cells = missing_cells(session)
        if criterion is not None:
            cells = [(c, alt) for c, alt in cells if c.pk == criterion.pk]
        for criterion, alternative in cells:
            name = f"value_{criterion.pk}_{alternative.pk}"
            initial = alternative.values.get(criterion.name)
            entry = catalogue.get(criterion.key, {})
            if is_yes_no(entry):
                choices = self.BINARY_CHOICES if entry.get("type") == "binary" else self.BOOLEAN_CHOICES
                self.fields[name] = forms.ChoiceField(
                    choices=choices, label=criterion.name,
                    initial="" if initial is None else str(int(initial)),
                )
            elif criterion.key.startswith(PRODUCTIVITY_PREFIX):
                self.fields[name] = QualitativeValueField(label=criterion.name, initial=initial)
            else:
                self.fields[name] = ValueField(label=criterion.name, initial=initial)
            row = rows.setdefault(criterion.pk, {"criterion": criterion, "cells": {}})
            row["cells"][alternative.pk] = name
        # Rows with one cell per alternative (None: calculated)
        self.rows = [
            {
                "criterion": row["criterion"],
                "binary": is_yes_no(catalogue.get(row["criterion"].key, {})),
                "cells": [
                    self[row["cells"][alt.pk]] if alt.pk in row["cells"] else None
                    for alt in self.alternatives
                ],
            }
            for row in rows.values()
        ]

    def save(self) -> None:
        alternatives = {alt.pk: alt for alt in self.alternatives}
        criteria = {row["criterion"].pk: row["criterion"] for row in self.rows}
        for name, value in self.cleaned_data.items():
            _, criterion_pk, alternative_pk = name.split("_")
            criterion = criteria[int(criterion_pk)]
            if isinstance(value, str):  # binary choice
                value = float(value)
            alternatives[int(alternative_pk)].values[criterion.name] = value
        DecisionMatrix.objects.bulk_update(alternatives.values(), ["values"])

# ------------------------------------------------------------------
# Form 1: basic settings (always shown)
# ------------------------------------------------------------------

class BaseConfigForm(forms.Form):
    """
    Collects the top-level choices that drive which fields appear in Forms 2 and 3.
    Saved to: session.scenario, .method, .weight_mode, .veto_type
    """
    scenario = forms.ChoiceField(
        choices=McdaSession.Scenario.choices, widget=forms.RadioSelect
    )
    method = forms.ChoiceField(
        choices=McdaSession.Method.choices, widget=forms.RadioSelect
    )
    weight_mode = forms.ChoiceField(
        choices=McdaSession.WeightMode.choices, widget=forms.RadioSelect
    )
    veto_type = forms.ChoiceField(
        choices=McdaSession.VetoType.choices, widget=forms.RadioSelect
    )

    def save(self, session: McdaSession) -> None:
        data = self.cleaned_data
        session.scenario    = data["scenario"]
        session.method      = data["method"]
        session.weight_mode = data["weight_mode"]
        session.veto_type   = data["veto_type"]
        session.save()


# ------------------------------------------------------------------
# Form 2: conditional fields, dynamically built from session state
# ------------------------------------------------------------------

class WeightsThresholdsForm(forms.Form):
    """
    Fields are added dynamically in __init__ based on Form 1 choices.
    All fields are optional at the Django level; required-ness is
    enforced in clean() based on the session context.

    Thresholds are absolute differences in the unit of each criterion:
    indifference (PROMETHEE-like and PROMETHEE), preference (PROMETHEE) and
    veto (with a veto). Binary criteria have none; qualitative criteria only
    a veto (0.5 or 1). Thresholds that are not shown keep their saved value
    (from the sliders of step 3).

    Saved to: session.group_weights, .local_weights, .criterion_weights,
              .thresholds, .veto_thresholds, .penalty_factor
    """
    # Threshold kinds in table order: (field prefix, applies to session)
    THRESHOLDS = (
        ("indifference", lambda s: s.method in ("promethee_like", "promethee")),
        ("preference", lambda s: s.method == "promethee"),
        ("veto", lambda s: s.veto_type not in (None, "no")),
    )

    def __init__(self, session: McdaSession, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.session = session
        self.criteria = list(session.criteria.values_list("name", flat=True))
        self.groups = used_group_names(session)
        self.weight_range = (session.scenario or "").startswith("bounded")

        if session.scenario != "random":
            # -- group_weights: weight_mode in {group, hierarchical} -----
            if session.weight_mode in ("group", "hierarchical"):
                for group in self.groups:
                    self.fields[f"group_weight_{group}"] = WeightField(
                        label=f"Weight — {group.title()}", required=False
                    )

            # -- local_weights: weight_mode in hierarchical, flat --------
            if session.weight_mode in ("hierarchical", "flat"):
                for criterion in self.criteria:
                    self.fields[f"local_weight_{criterion}"] = WeightField(
                        label=f"Criterion weight — {criterion}", required=False
                    )

        # -- thresholds, in the unit of the criterion -----------------
        self.threshold_kinds = [kind for kind, applies in self.THRESHOLDS if applies(session)]
        self.criterion_kinds = criterion_kinds(session) if self.threshold_kinds else {}
        for kind in self.threshold_kinds:
            for criterion in self.criteria:
                ckind = self.criterion_kinds[criterion]
                label = f"{kind.capitalize()} threshold — {criterion}"
                if ckind == BINARY or (ckind == QUALITATIVE and kind != "veto"):
                    continue
                if ckind == QUALITATIVE:
                    self.fields[f"{kind}_{criterion}"] = qualitative_veto_field(label=label)
                else:
                    self.fields[f"{kind}_{criterion}"] = ThresholdField(label=label)

        # -- penalty_factor: veto_type == "soft" ----------------------
        if session.veto_type == "soft":
            self.fields["penalty_factor"] = PositiveFloatField(
                label="Penalty factor", required=False
            )

    def initial_from(self, values: dict) -> None:
        """Fill the initial values from saved settings: McdaSession fields
        (see McdaDefaults.SETTINGS_FIELDS). Only the current criteria and
        groups are used; values are converted to the shape of the fields."""
        def weight(value):
            if value is None:
                return None
            if self.weight_range:
                return list(value) if isinstance(value, (list, tuple)) else [value, value]
            return sum(value) / 2 if isinstance(value, (list, tuple)) else value

        group_weights = values.get("group_weights") or {}
        criterion_weights = values.get("criterion_weights") or {}
        local_weights = {}
        for weights in (values.get("local_weights") or {}).values():
            local_weights.update(weights)
        thresholds = values.get("thresholds") or {}
        vetoes = values.get("veto_thresholds") or {}

        initial = {}
        for group in self.groups:
            initial[f"group_weight_{group}"] = weight(group_weights.get(group))
        for criterion in self.criteria:
            if self.session.weight_mode == "hierarchical":
                # Within a group, flat weights have the same ratios
                local = local_weights.get(criterion, criterion_weights.get(criterion))
            else:
                local = criterion_weights.get(criterion)
            initial[f"local_weight_{criterion}"] = weight(local)
            threshold = thresholds.get(criterion)
            if isinstance(threshold, (list, tuple)):
                initial[f"indifference_{criterion}"], initial[f"preference_{criterion}"] = threshold
            elif threshold is not None:
                initial[f"indifference_{criterion}"] = threshold
            veto = vetoes.get(criterion)
            if veto is not None and self.criterion_kinds.get(criterion) == QUALITATIVE:
                veto = str(float(veto))  # a choice
            initial[f"veto_{criterion}"] = veto
        initial["penalty_factor"] = values.get("penalty_factor")
        self.initial.update({
            name: value for name, value in initial.items()
            if name in self.fields and value is not None
        })

    def clean(self):
        cleaned = super().clean()
        session = self.session

        if session.scenario != "random":
            if session.weight_mode in ("group", "hierarchical"):
                for group in self.groups:
                    if not cleaned.get(f"group_weight_{group}"):
                        self.add_error(
                            f"group_weight_{group}",
                            "Required when weight mode is group or hierarchical."
                        )
            if session.weight_mode in ("hierarchical", "flat"):
                for name in self.criteria:
                    if not cleaned.get(f"local_weight_{name}"):
                        self.add_error(
                            f"local_weight_{name}",
                            "Required for hierarchical weighting."
                        )

        # Thresholds must increase: indifference <= preference <= veto
        # (an empty veto: no veto on that criterion)
        for name in self.criteria:
            check_threshold_order(self, [(kind, f"{kind}_{name}") for kind in self.threshold_kinds])

        if session.veto_type == "soft" and cleaned.get("penalty_factor") is None:
            self.add_error("penalty_factor", "Required for soft veto.")

        return cleaned

    def save(self, session: McdaSession) -> None:
        """Normalize the weights and save them as session attributes."""
        d = self.cleaned_data
        criteria = self.criteria

        if session.scenario != "random":
            def maybe_normalize(weights: dict, session: McdaSession):
                if not session.scenario.startswith("bounded"):
                    total = sum(weights.values())
                    if total != 1:
                        return {k: w/total for k, w in weights.items()}
                return weights

            if session.weight_mode in ("group", "hierarchical"):
                group_weights = {g: d[f"group_weight_{g}"] for g in self.groups}
                session.group_weights = maybe_normalize(group_weights, session)

            if session.weight_mode == "hierarchical":
                # Each criterion only in its own group
                session.local_weights = {}
                for group in self.groups:
                    crit_weights = {
                        c: d[f"local_weight_{c}"]
                        for c in session.criteria.filter(group__name=group)
                        .values_list("name", flat=True)
                    }
                    session.local_weights[group] = maybe_normalize(crit_weights, session)

            if session.weight_mode == "flat":
                crit_weights = {c: d[f"local_weight_{c}"] for c in criteria}
                session.criterion_weights = maybe_normalize(crit_weights, session)

        # Thresholds as [q, p]; those not shown keep their saved value
        keys = {"indifference": "q", "preference": "p", "veto": "v"}
        values = {}
        for c in criteria:
            given = {keys[kind]: d.get(f"{kind}_{c}") for kind in self.threshold_kinds
                     if f"{kind}_{c}" in self.fields}
            if given:
                values[c] = given
        save_thresholds(session, values)

        if session.veto_type == "soft":
            session.penalty_factor = d["penalty_factor"]

        session.save()


# ------------------------------------------------------------------
# Form 3: sampling & uncertainty parameters
# ------------------------------------------------------------------

class SamplingConfigForm(forms.Form):
    """
    Only shown for uncertain scenarios.
    Fields are added dynamically based on scenario and weight_mode.

    Saved to: session.n_samples, .group_ranks, .local_ranks, .crit_ranks
    """

    def __init__(self, session: McdaSession, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.session = session
        criteria = session.criteria
        groups = session.groups.filter(criteria__used=True).distinct()
        n_crit = len(criteria)
        n_groups = len(groups)

        # -- n_samples: scenario != deterministic
        self.fields["n_samples"] = forms.IntegerField(
            label="Number of samples", min_value=1, required=False
        )

        # Ranks: only the ordered scenarios use them (see mcda.get_active_constraints)
        self.use_ranks = (session.scenario or "").endswith("ordered")
        if self.use_ranks:
            # -- group ranks -----
            if session.weight_mode in ("group", "hierarchical"):
                for group in groups:
                    self.fields[f"group_rank_{group.name}"] = forms.IntegerField(
                        label=group.name, required=False,
                        min_value=1, max_value=n_groups,
                    )
            # -- local criterion ranks --------
            if session.weight_mode == "hierarchical":
                for criterion in criteria:
                    field_name = f"rank_{criterion.group.name}_{criterion.name}"
                    self.fields[field_name] = forms.IntegerField(
                        label=criterion.name, required=False, min_value=1
                    )
            # -- criterion ranks --------
            elif session.weight_mode == "flat":
                for criterion in criteria:
                    self.fields[f"rank_{criterion.name}"] = forms.IntegerField(
                        label=criterion.name, required=False,
                        min_value=1, max_value=n_crit,
                    )

    def initial_from(self, values: dict) -> None:
        """Fill the initial values from saved settings (McdaSession fields)."""
        initial = {"n_samples": values.get("n_samples")}
        for group, rank in (values.get("group_ranks") or {}).items():
            initial[f"group_rank_{group}"] = rank
        for criterion, rank in (values.get("crit_ranks") or {}).items():
            initial[f"rank_{criterion}"] = rank
        for group, ranks in (values.get("local_ranks") or {}).items():
            for criterion, rank in ranks.items():
                initial[f"rank_{group}_{criterion}"] = rank
        self.initial.update({
            name: value for name, value in initial.items()
            if name in self.fields and value is not None
        })

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get("n_samples"):
            self.add_error("n_samples", "Required for uncertainty analysis.")
        return cleaned

    def save(self, session: McdaSession) -> None:
        data = self.cleaned_data
        session.n_samples = data.get("n_samples")

        # Save the ranking fields to the associated session variable
        for field_name in data:
            if data[field_name] is None:
                continue
            if field_name.startswith("group_rank_"):
                session.group_ranks[field_name[11:]] = data[field_name]
            elif field_name.startswith("rank_"):
                if session.weight_mode == "flat":
                    session.crit_ranks[field_name[5:]] = data[field_name]
                elif session.weight_mode == "hierarchical":
                    group, crit = field_name.split('_', 2)[1:]
                    if group not in session.local_ranks:
                        session.local_ranks[group] = {}
                    session.local_ranks[group][crit] = data[field_name]

        session.save()
