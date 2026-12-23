"""PROMETHEE thresholds per criterion: which ones apply, and their defaults.

Thresholds are absolute differences, in the unit of the criterion
(see mcda.preference_difference): q (indifference), p (preference) and
v (veto). A session stores them as thresholds = {criterion: [q, p]} and
veto_thresholds = {criterion: v}; a criterion without a veto is left out.

Kinds of criteria:
- binary: values 0 or 1 (presence, yes/no). No thresholds: any difference
  is a full preference, and there is no veto.
- qualitative: low / medium / high, stored as 0 / 0.5 / 1. Only a veto,
  of 0.5 (one level worse) or 1 (low against high).
- quantitative: all three thresholds, between 0 and the spread of the values.
"""
import math

from .catalogue import PRODUCTIVITY_PREFIX, QUALITY_PREFIX, is_yes_no

QUALITATIVE_VALUES = ("low", "medium", "high")

BINARY, QUALITATIVE, QUANTITATIVE = "binary", "qualitative", "quantitative"
QUALITATIVE_VETOES = (0.5, 1.0)

# Defaults, as fractions of the best value
DEFAULT_FRACTIONS = {"q": 0.05, "p": 0.5, "v": 1.0}


def criterion_kind(criterion, entry: dict, alternatives=()) -> str:
    """BINARY, QUALITATIVE or QUANTITATIVE. `entry` is the catalogue entry of
    the criterion. Productivity KPIs are qualitative, and so are quality
    parameters with a low/medium/high value in an experiment."""
    if is_yes_no(entry):
        return BINARY
    if criterion.key.startswith(PRODUCTIVITY_PREFIX):
        return QUALITATIVE
    if criterion.key.startswith(QUALITY_PREFIX):
        for alt in alternatives:
            for param in (alt.experiment.quality_parameters if alt.experiment else []):
                if (param["name"] == criterion.name and isinstance(param.get("value"), str)
                        and param["value"].strip().lower() in QUALITATIVE_VALUES):
                    return QUALITATIVE
    return QUANTITATIVE


def _bounds(value) -> tuple[float, float] | None:
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        return float(value[0]), float(value[-1])
    return float(value), float(value)


def spread(values) -> float:
    """From the lowest lower bound to the highest upper bound of `values`
    (numbers, [lo, hi] ranges or None)."""
    bounds = [b for b in map(_bounds, values) if b is not None]
    if not bounds:
        return 0.0
    return max(hi for _, hi in bounds) - min(lo for lo, _ in bounds)


def round_sig(value: float, digits: int = 3) -> float:
    """`value` rounded to `digits` significant digits."""
    if value == 0 or not math.isfinite(value):
        return value
    return round(value, digits - 1 - math.floor(math.log10(abs(value))))


def slider_step(width: float) -> float:
    """A step of about 1/100 of the slider width."""
    return round_sig(width / 100, 1) if width > 0 else 1


def best_value(values, direction: str) -> float | None:
    """The value (midpoint of a range) of the best alternative."""
    mids = [sum(b) / 2 for b in map(_bounds, values) if b is not None]
    if not mids:
        return None
    try:
        target = float(direction)
    except ValueError:
        return min(mids) if direction == "min" else max(mids)
    return min(mids, key=lambda m: abs(m - target))


def default_thresholds(kind: str, values, direction: str) -> dict:
    """{q, p, v} for a criterion with these alternative values. v is None
    for no veto: a veto larger than the spread can never be triggered."""
    if kind == BINARY:
        return {"q": 0.0, "p": 0.0, "v": None}
    if kind == QUALITATIVE:
        return {"q": 0.0, "p": 0.0, "v": 1.0}
    width = spread(values)
    best = abs(best_value(values, direction) or 0.0)
    if best == 0:  # e.g. a scrap rate of 0: relative to the largest value instead
        best = max((abs(x) for b in map(_bounds, values) if b is not None for x in b), default=0.0)
    q, p, v = (round_sig(best * DEFAULT_FRACTIONS[k]) for k in "qpv")
    # A veto of 0 would exclude any worse alternative: no veto instead
    return {"q": min(q, width), "p": min(p, width), "v": v if 0 < v <= width else None}


def session_thresholds(session, criterion) -> dict | None:
    """The saved {q, p, v} of `criterion`, or None if not saved."""
    saved = (session.thresholds or {}).get(criterion.name)
    if saved is None:
        return None
    q, p = (saved[0], saved[-1]) if isinstance(saved, (list, tuple)) else (saved, saved)
    return {"q": q, "p": p, "v": (session.veto_thresholds or {}).get(criterion.name)}


def criterion_kinds(session) -> dict[str, str]:
    """{criterion name: kind} of the used criteria of `session`."""
    from .catalogue import entries_by_key
    alternatives = list(session.alternatives.select_related("experiment"))
    catalogue = entries_by_key(session.role, alternatives)
    return {
        c.name: criterion_kind(c, catalogue.get(c.key, {}), alternatives)
        for c in session.criteria
    }


def thresholds_of(session, criterion, kind: str, values) -> dict:
    """The saved {q, p, v} of `criterion`, else the defaults."""
    return session_thresholds(session, criterion) or default_thresholds(
        kind, values, criterion.direction)


def ensure_thresholds(session) -> None:
    """Give every used criterion of `session` without saved thresholds
    the defaults, so the MCDA settings can start from them."""
    thresholds = dict(session.thresholds or {})
    vetoes = dict(session.veto_thresholds or {})
    missing = [c for c in session.criteria if c.name not in thresholds]
    if not missing:
        return
    kinds = criterion_kinds(session)
    alternatives = list(session.alternatives.all())
    for criterion in missing:
        values = [alt.values.get(criterion.name) for alt in alternatives]
        default = default_thresholds(kinds[criterion.name], values, criterion.direction)
        thresholds[criterion.name] = [default["q"], default["p"]]
        if default["v"] is not None:
            vetoes[criterion.name] = default["v"]
    session.thresholds, session.veto_thresholds = thresholds, vetoes
    session.save(update_fields=["thresholds", "veto_thresholds"])
