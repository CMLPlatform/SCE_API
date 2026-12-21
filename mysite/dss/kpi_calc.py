"""KPI calculation and result-formatting helpers, shared by the
DSS API views and the UI views."""
import math

import numpy as np
import pandas as pd

from django.conf import settings

from .models import McdaSession, DecisionMatrix, Criterion, CritGroup


# -----------------------------------
# Results view construction functions
# -----------------------------------

# Define display order and labels
RESULT_NAMES = {
    "decision_matrix":     "Performance matrix",
    "pairwise_prefs":      "Pairwise preference matrix",
    "net_flow_scores":     "PROMETHEE flows & Net flow scores (NFS)",
    "outrank_probability": "Pairwise outranking probabilities (based on NFS)",
    "sampler_stats":       "Sampling diagnostics",
    "win_probability":     "Winning probabilities",
    "expected_rank":       "Expected rank (lower is better)",
    "rank_acceptability":  "Rank acceptability indices",
    "mean_net_flows":      "Mean net flow scores",
    "mean_weights":        "Mean sampled weights",
    "samples_used":        "Rejection sampling diagnostics",
}

def format_number(value, digits: int = 3) -> str:
    """A number for display with `digits` significant digits, without
    scientific notation: 12,346 · 1.24 · 0.00123. Whole numbers (also
    floats such as ranks) keep all their digits, without decimals. None
    and NaN (e.g. the diagonal of a pairwise matrix) give a dash."""
    if value is None:
        return "–"
    if isinstance(value, (bool, np.bool_)):
        return str(value)
    if isinstance(value, (np.integer, int)):
        return f"{int(value):,}"
    value = float(value)
    if math.isnan(value):
        return "–"
    if math.isinf(value):
        return str(value)
    if value.is_integer():  # E.g. ranks: 2, not 2.00
        return f"{int(value):,}"
    decimals = max(0, digits - 1 - math.floor(math.log10(abs(value))))
    return f"{value:,.{decimals}f}"


def _format(value) -> str:
    """Normalise numpy scalars and format numbers for display."""
    if value is None or isinstance(value, (np.floating, float, np.integer, int)):
        return format_number(value)
    return str(value)

def _df_to_ctx(df: pd.DataFrame) -> dict:
    return {
        "index_name": df.index.name or "",
        "headers": list(df.columns),
        "rows": [
            (str(idx), [_format(v) for v in row])
            for idx, row in zip(df.index, df.values)
        ],
    }

def _series_to_ctx(series: pd.Series) -> dict:
    return {
        "index_name": series.index.name or "",
        "value_name": series.name or "Value",
        "rows": [(str(idx), _format(v)) for idx, v in series.items()],
    }

def _build_sections(result: dict) -> list[dict]:
    """Convert the data in results to a list of sections"""
    sections = []
    for key, label in RESULT_NAMES.items():
        if key not in result:
            continue
        value = result[key]

        if isinstance(value, pd.DataFrame):
            sections.append({
                "key": key, "label": label, "type": "dataframe", "data": _df_to_ctx(value)
            })
        elif isinstance(value, pd.Series):
            sections.append({
                "key": key, "label": label, "type": "series", "data": _series_to_ctx(value)
            })
        else:
            sections.append({
                "key": key, "label": label, "type": "scalar", "data": _format(value)
            })

    return sections

# -----------------------------------
# KPI calculation helper functions
# -----------------------------------

# wages, electricity carbon intensity, electricity price
country_data = pd.read_csv(settings.DATA_DIR / "country_data.csv", index_col="country")
# price, carbon footprint of consumables
material_data = pd.read_csv(settings.DATA_DIR / "material_data.csv", index_col="material")
MULTIPLIERS = {"h": 1/3600, "min": 1/60, "s": 1, "kg": 1, "g": 1/1000, "mg": 10**-6, "m3": 1, "L": 1/1000}

def lookup(info: str, country: str):
    """Find the info for country (str or Country object) in country_data
    """
    country = str(country)  # also accept Country objects
    if country in country_data.index:
        value = country_data.loc[country, info]
        if value:
            return value
    return country_data.loc["?", info]

def qual_to_val(value: str):
    """Convert a qualitative KPI value to a number between 0-1."""
    try:  # Try to convert to float
        return float(value)
    except (ValueError, TypeError):
        mapping = {'high': 1, 'medium': 0.5, 'low': 0}
        return mapping[value.lower()]

# Welding station assumptions the PD user does not provide
PD_STATION_DEFAULTS = {
    "laser_efficiency": 34,
    "n_operators": 3,
    "welding_station_power_kw": 21.7,
}

def pd_kpi_input(experiment: dict) -> dict:
    """Complete validated experiment data with default station data."""
    return {**PD_STATION_DEFAULTS, **experiment}

def create_criteria(session: McdaSession, role: str="pd"):
    """Create default groups and criteria"""
    cost = CritGroup.objects.create(session=session, name="Economic")
    sust = CritGroup.objects.create(session=session, name="Sustainability")
    qual = CritGroup.objects.create(session=session, name="Technical quality")
    Criterion.objects.create(session=session, name="Process energy use", group=sust, direction="min")
    Criterion.objects.create(session=session, name="Process carbon footprint", group=sust, direction="min")
    if role == "kam":
        circ = CritGroup.objects.create(session=session, name="Circularity")
        oper = CritGroup.objects.create(session=session, name="Productivity")
        Criterion.objects.create(session=session, name="Total production costs", group=cost, direction="min")
        Criterion.objects.create(session=session, name="Maintenance costs", group=cost, direction="min")
        Criterion.objects.create(session=session, name="Production cycle time", group=oper, direction="min")
        Criterion.objects.create(session=session, name="Product carbon footprint", group=sust, direction="min")
        Criterion.objects.create(session=session, name="Scrap rate", group=circ, direction="min")
        Criterion.objects.create(session=session, name="Recyclability", group=circ, direction="max")
        return qual, oper
    else:
        Criterion.objects.create(session=session, name="Operating costs", group=cost, direction="min")
    return qual, None

def calculate_experiment_kpis(exp: dict, role: str) -> dict:
    """
    Compute the KPI values for a single experiment or alternative.

    Converts consumable flow rates to absolute usage, then derives cost,
    energy-use, and carbon-footprint KPIs shared by all users. For the
    KAM user, additionally accounts for scrap-adjusted yield, maintenance
    and material costs, amortized CAPEX, and operational-efficiency KPIs.

    Parameters:
        exp: A single experiment's data with snake_case keys (one entry
            of `valid_data`), containing weld parameters, station hardware,
            consumables, quality parameters, and for KAM: materials,
            operational efficiency data. For KAM, use
            `WeldingSetup.as_kpi_input()`; for PD, `pd_kpi_input()`.
        role: Either "pd" or "kam". Determines the KPI set.

    Returns:
        dict: KPI name -> value, ready to store as a DecisionMatrix row.

    Raises:
        RuntimeError: If a consumable's quantity/time unit or material
            name is not recognised.
    """
    processing_time = exp["weld_length"] / exp["weld_speed"]
    consumables_use = {}
    for cons in exp["consumables"]:
        qnt_unit, time_unit = cons["unit"].split("/")
        if qnt_unit not in MULTIPLIERS:
            raise RuntimeError(f"Cannot process unit '{qnt_unit}'")
        elif time_unit not in MULTIPLIERS:
            raise RuntimeError(f"Cannot process unit '{time_unit}'")
        elif cons["name"] not in material_data.index:
            raise RuntimeError(f"Material '{cons["name"]}' not recognised.")
        amount = cons["flow_rate"] * MULTIPLIERS[qnt_unit] * \
                processing_time * MULTIPLIERS[time_unit]
        consumables_use[cons["name"]] = amount

    if role == "kam":
        cycle_time = exp["cycle_time"]
        yield_rate = 1 - exp["scrap_rate"]
        if yield_rate == 0:
            raise ZeroDivisionError
    else:  # Simplifications for the PD user
        cycle_time = processing_time
        yield_rate = 1
    consumables_costs = sum([
        amount * material_data.loc[cons, "price"]
        for cons, amount in consumables_use.items()
    ])
    labour_costs = (
        cycle_time/3600 * lookup("wages", exp["country"]) * exp["n_operators"]
    )
    process_energy_use = (
        processing_time * exp["laser_power_kw"] / (exp["laser_efficiency"] / 100)
        + cycle_time * exp["welding_station_power_kw"]
    ) / 3600
    operating_costs = consumables_costs + labour_costs + (
        process_energy_use * lookup("electricity_price", exp["country"])
    )
    consumables_footprint = sum([
        amount * material_data.loc[cons, "CO2eq"]
        for cons, amount in consumables_use.items()
    ])
    proc_carbon_footprint = consumables_footprint + (
        process_energy_use * lookup("electricity_CO2eq", exp["country"])
    )
    if role == "kam":
        annual_production = 240 * 16 * 3600 / cycle_time
        operating_costs += exp["maintenance_costs"] / annual_production
        material_costs = sum([
            mat["weight"] * material_data.loc[mat["name"], "price"]
            for mat in exp["materials"]
        ])
        material_footprint = sum([
            mat["weight"] * material_data.loc[mat["name"], "CO2eq"]
            for mat in exp["materials"]
        ])
        service_life = 15
        capex = exp.get("capex") or 1036000
        amortized_capex = capex / (service_life * annual_production)
        total_production_costs = (
            operating_costs + material_costs + amortized_capex
        ) / yield_rate
        prod_carbon_footprint = (
            (proc_carbon_footprint + material_footprint) / yield_rate
        )

    # Create dict of KPIs
    kpi_dict = {
        "Process energy use": process_energy_use,
        "Operating costs": operating_costs,
        "Process carbon footprint": proc_carbon_footprint,
    }
    for kpi in exp["quality_parameters"]:
        kpi_dict[kpi["name"]] = kpi["value"]
    if role == "kam":
        kam_kpis = {
            "Maintenance costs": exp["maintenance_costs"],
            "Scrap rate": exp["scrap_rate"],
            "Recyclability": qual_to_val(exp["recyclability"]),
            "Production cycle time": cycle_time,
            "Total production costs": total_production_costs,
            "Product carbon footprint": prod_carbon_footprint,
        }
        kpi_dict.update(kam_kpis)
        for kpi in exp["productivity"]:
            kpi_dict[kpi["name"]] = qual_to_val(kpi["value"])

    return kpi_dict

def calculate_kpis(valid_data: list, role: str="pd") -> McdaSession:
    """
    Calculate the KPIs (criteria) of interest for the role (pd or kam)
    and attach these to a new McdaSession.

    Creates the session's criteria groups (via `create_criteria`),
    registers the dynamic quality parameters 
    and for KAM, operational efficiency criteria. 
    Then convert each experiment in `valid_data` to a DecisionMatrix row.

    Args:
        valid_data: List of validated expemcdariment dicts, as produced by
            the PD or KAM serializer. All entries are assumed to share
            the same set of quality parameters / operational-efficiency
            criteria as `valid_data[0]`.
        role: Either "pd" or "kam". Determines which criteria are
            created and which KPIs are calculated per experiment.

    Returns:
        McdaSession: The newly created session, with criteria, groups,
        and one DecisionMatrix row per experiment attached.
    """
    # Start a session and initiate groups and criteria
    session = McdaSession.objects.create(role=role)
    quality_group, oper_group = create_criteria(session, role=role)
    for kpi in valid_data[0]["quality_parameters"]:
        Criterion.objects.create(
            session=session, name=kpi["name"],
            group=quality_group, direction=kpi["target"],
        )
    if oper_group:
        for kpi in valid_data[0]["productivity"]:
            Criterion.objects.create(
                session=session, name=kpi["name"],
                group=oper_group, direction=kpi["target"],
            )
    
    # Extract data from all experiments, compute and store KPIs
    alternative_prefix = "Experiment #" if role == "pd" else "Welding station #"
    for experiment in valid_data:
        kpi_dict = calculate_experiment_kpis(experiment, role)
        name = alternative_prefix + str(experiment["experiment_id"])
        DecisionMatrix.objects.create(
            session=session, name=name, values=kpi_dict
        )
    return session
