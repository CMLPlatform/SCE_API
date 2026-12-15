"""Generate or update the DSS criteria catalogue (dss/data/criteria_catalogue.json).

Run with `python manage.py runscript make_criteria_catalogue`.

The catalogue lists every criterion a user can select in the DSS, grouped:
- KPIs calculated by dss.kpi_calc.calculate_experiment_kpis (source "kpi"),
- LCA indicators of the EF v3.1 family (source "lca"),
- attributes of the dpp models (source "dpp"), one group per model.

Each entry has a "type" that says how it can be used as a criterion:
"min" or "max" (minimise or maximise), "binary" (present yes/no, scored 1/0)
or null (not usable until someone annotates it).

dpp fields, by kind ("field_type"):
- automatically filled fields (keys, auto_now, editable=False, *_unit) are skipped;
- boolean fields are "min" or "max" (True scores 1, False 0): "max" by default,
  "min" where False is better (see DEFAULT_TYPES);
- numeric fields default to null, because only a person can tell whether more
  is better (see DEFAULT_TYPES);
- ManyToMany fields count the linked objects ("count"), type null by default;
- all other fields (text, choices, links, dates, files, ...) are "binary" when
  they are optional (null or blank), labelled "<label> available", and skipped
  when required: a required value is always present, so it cannot tell
  alternatives apart.

Re-running the script keeps manual changes: entries are matched by "key", and
edits (type, label, group, enabled, roles, calculated_for, unit, description)
are kept. Entries added by hand (not generated) are kept as well, except dpp
entries: those the script no longer generates are dropped (and printed).
"""
import json
from pathlib import Path

from django.apps import apps
from django.db import models
from django.utils.text import capfirst

CATALOGUE_PATH = Path(__file__).resolve().parent.parent / "dss" / "data" / "criteria_catalogue.json"
ANNOTATIONS = ("type", "label", "enabled", "roles", "calculated_for", "unit", "description")
BOTH = ["pd", "kam"]

# (label, group, type, unit, roles), in the order of calculate_experiment_kpis
KPIS = [
    ("Process energy use", "Sustainability", "min", "kWh", BOTH),
    ("Process carbon footprint", "Sustainability", "min", "kg CO2-eq", BOTH),
    ("Product carbon footprint", "Sustainability", "min", "kg CO2-eq", ["kam"]),
    ("Operating costs", "Economic", "min", "€", BOTH),
    ("Total production costs", "Economic", "min", "€", ["kam"]),
    ("Maintenance costs", "Economic", "min", "€/year", ["kam"]),
    ("Scrap rate", "Circularity", "min", "", ["kam"]),
    ("Recyclability", "Circularity", "max", "", ["kam"]),
    ("Production cycle time", "Productivity", "min", "s", BOTH),
]
# KPIs that only the calculation of some roles provides; other roles enter them
# by hand (see dss.catalogue.is_computable). The PD calculation has no cycle time.
KPI_CALCULATED_FOR = {
    "Production cycle time": ["kam"],
}
KPI_DESCRIPTIONS = {
    "Process carbon footprint": "Greenhouse gas emissions of the welding process only "
                                "(electricity and consumables), from the LCA.",
    "Product carbon footprint": "Greenhouse gas emissions of the welded product, cradle to gate, "
                                "from the LCA.",
}

LCA_GROUP = "Environmental impacts (EF v3.1)"
LCA_FAMILY = "EF v3.1"
EF31_INDICATORS = [
    "acidification", "climate change", "ecotoxicity: freshwater",
    "energy resources: non-renewable", "eutrophication: freshwater",
    "eutrophication: marine", "eutrophication: terrestrial",
    "human toxicity: carcinogenic", "human toxicity: non-carcinogenic",
    "ionising radiation: human health", "land use",
    "material resources: metals/minerals", "ozone depletion",
    "particulate matter formation", "photochemical oxidant formation: human health",
    "water use",
]

# Models describing the product, its maker or its manufacturing. Fields of other
# models (exchanges, publishing, LCA bookkeeping) are listed but disabled.
ENABLED_MODELS = {
    "Organization", "Company", "Facility", "ProductModel", "ProductProperties",
    "DppDetails", "Process", "Material", "ReplaceableComponent", "CircularityScore",
}
# Directions that need no discussion; other numeric fields stay null
DEFAULT_TYPES = {
    "Material.recycled_fraction": "max", "Material.recyclable_fraction": "max",
    "Material.biobased_fraction": "max", "Material.renewable_fraction": "max",
    "DppDetails.warranty_period": "max",
    "DppDetails.spare_parts_availability_duration": "max",
    "ProductProperties.weight": "min",
    "DppDetails.compliance_documents": "max",
    # Booleans where False is better
    "Process.is_outsourced": "min",
    "SecondaryProduct.is_waste": "min",
    "ProductExchange.is_proxy": "min",
    "EnvExchange.is_proxy": "min",
}
NUMERIC_TYPES = (models.IntegerField, models.FloatField, models.DecimalField)
# field_type of optional fields that are scored present (1) or absent (0)
PRESENCE_KINDS = (
    ((models.ForeignKey, models.OneToOneField), "link"),
    ((models.DateField, models.TimeField, models.DurationField), "date"),
    (models.FileField, "file"),
    (models.JSONField, "data"),
)


def is_automatic(field) -> bool:
    """Fields the user does not fill in: keys, timestamps, non-editable
    bookkeeping and unit selectors (which have defaults)."""
    return (
        isinstance(field, models.AutoField) or field.primary_key
        or getattr(field, "auto_now", False) or getattr(field, "auto_now_add", False)
        or not field.editable or field.name.endswith("_unit")
    )


def classify(field) -> tuple[str | None, str | None]:
    """(field_type, default type) of a DPP field, or None to skip it."""
    if is_automatic(field) or field.name in ["id"]:
        return None, None
    if isinstance(field, models.ManyToManyField):
        return "count", None
    if isinstance(field, models.BooleanField):
        return "boolean", "max"
    if isinstance(field, NUMERIC_TYPES) and not field.choices:
        return "number", None
    if not (field.null or field.blank):
        return None, None  # always present
    for types, kind in PRESENCE_KINDS:
        if isinstance(field, types):
            return kind, "binary"
    return "text", "binary"  # text, choices, URLs, e-mail, UUIDs, ...


def lca_indicators() -> list[tuple[str, str]]:
    """(name, unit) of the EF v3.1 indicators known to the database,
    or the standard list if no LCA has run yet. Sub-indicators for
    (in)organics are left out, as in dpp.lca."""
    from dpp.lca import EXCLUDED_METHODS  # Import here: loads Brightway
    ImpactIndicator = apps.get_model("dpp", "ImpactIndicator")
    found = {}
    for name, unit in ImpactIndicator.objects.filter(
        indicator_set__name=LCA_FAMILY
    ).values_list("method", "unit"):
        if not EXCLUDED_METHODS.search(name):
            found.setdefault(name.lower(), (name, unit))
    return list(found.values()) or [(name, "") for name in EF31_INDICATORS]


def dpp_entries() -> dict[str, list[dict]]:
    """One group per concrete dpp model, holding its usable own fields."""
    groups = {}
    for model in apps.get_app_config("dpp").get_models():
        if model._meta.abstract:
            continue
        entries = []
        for field in model._meta.get_fields(include_parents=False):
            own = getattr(field, "concrete", False) or isinstance(field, models.ManyToManyField)
            if not own or field.auto_created:
                continue  # reverse relations, parent links
            kind, ctype = classify(field)
            if kind is None:
                continue
            path = f"{model.__name__}.{field.name}"
            label = str(field.verbose_name)  # capfirst keeps capitals such as "TARIC"
            label = f"Number of {label}" if kind == "count" else capfirst(label)
            ctype = DEFAULT_TYPES.get(path, ctype)
            if ctype == "binary":
                label += " available"
            entries.append({
                "key": f"dpp:{path}",
                "label": label,  # The group names the model
                "source": "dpp",
                "type": ctype,
                "unit": "",
                "roles": BOTH,
                "enabled": model.__name__ in ENABLED_MODELS,
                "description": str(field.help_text or ""),
                "model": model.__name__,
                "field": field.name,
                "field_type": kind,
            })
        if entries:
            groups[f"DPP: {capfirst(str(model._meta.verbose_name))}"] = entries
    return groups


def generate() -> list[dict]:
    """The catalogue as the script would make it without manual changes."""
    groups: dict[str, list[dict]] = {}
    for label, group, ctype, unit, roles in KPIS:
        entry = {
            "key": f"kpi:{label}", "label": label, "source": "kpi", "type": ctype,
            "unit": unit, "roles": roles, "enabled": True,
            "description": KPI_DESCRIPTIONS.get(label, ""),
        }
        if label in KPI_CALCULATED_FOR:
            entry["calculated_for"] = KPI_CALCULATED_FOR[label]
        groups.setdefault(group, []).append(entry)
    groups[LCA_GROUP] = [
        {
            "key": f"lca:{name.lower()}", "label": name[0].upper() + name[1:],
            "source": "lca", "type": "min", "unit": unit,
            # The PD calculation only runs the climate change method
            "roles": BOTH if name.lower() == "climate change" else ["kam"],
            "enabled": True, "description": f"{LCA_FAMILY}, cradle to gate",
        }
        for name, unit in lca_indicators()
    ]
    groups.update(dpp_entries())
    return [{"name": name, "entries": entries} for name, entries in groups.items()]


def merge(generated: list[dict], existing: list[dict], dropped: list | None = None) -> list[dict]:
    """Keep annotations, group placement and hand-made entries of `existing`.
    dpp entries that are no longer generated are dropped; their keys are
    appended to `dropped`."""
    old = {
        entry["key"]: (group["name"], entry)
        for group in existing for entry in group["entries"]
    }
    result: dict[str, list[dict]] = {group["name"]: [] for group in existing}
    seen = set()
    for group in generated:
        for entry in group["entries"]:
            group_name = group["name"]
            if entry["key"] in old:
                group_name, old_entry = old[entry["key"]]
                entry.update({k: old_entry[k] for k in ANNOTATIONS if k in old_entry})
            result.setdefault(group_name, []).append(entry)
            seen.add(entry["key"])
    for key, (group_name, entry) in old.items():
        if key in seen:
            continue
        if key.startswith("dpp:"):  # field removed, or no longer usable
            if dropped is not None:
                dropped.append(key)
        else:  # added by hand
            result.setdefault(group_name, []).append(entry)
    return [{"name": name, "entries": entries} for name, entries in result.items() if entries]


def run(*args):
    existing = []
    if CATALOGUE_PATH.exists():
        with open(CATALOGUE_PATH, encoding="utf-8") as f:
            existing = json.load(f)["groups"]
    dropped = []
    groups = merge(generate(), existing, dropped)
    CATALOGUE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(CATALOGUE_PATH, "w", encoding="utf-8", newline="\n") as f:
        json.dump({
            "_info": "DSS criteria catalogue. Generated by scripts/make_criteria_catalogue.py; "
                     "manual changes to type, label, enabled, roles, unit and description are kept. "
                     "type: min | max | binary | null (not selectable).",
            "groups": groups,
        }, f, indent=2, ensure_ascii=False)
        f.write("\n")
    n = sum(len(g["entries"]) for g in groups)
    usable = sum(1 for g in groups for e in g["entries"] if e["type"] and e["enabled"])
    print(f"Wrote {CATALOGUE_PATH}: {len(groups)} groups, {n} entries, {usable} selectable.")
    if dropped:
        print(f"Dropped {len(dropped)} dpp entries that are no longer generated: {', '.join(dropped)}")
