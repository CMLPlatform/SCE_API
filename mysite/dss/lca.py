import fnmatch
import json
from pathlib import Path

from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import ProtectedError, RestrictedError

from dpp.models import (
    Facility,
    Process,
    ProductExchange,
    ProductModel,
    ProductionLine,
    Transport,
    get_unknown_company,
)
from mysite.utils import UncertainValue


def add_input(
    process, line, name, unit, amount, exchange_type, flow_data=None, **exchange_fields
):
    input_product, _ = ProductModel.objects.update_or_create(name=name, unit=unit)
    exchange = ProductExchange(
        process=process,
        product=input_product,
        amount=float(amount),
        direction="in",
        type=exchange_type,
        **exchange_fields,
    )

    if isinstance(amount, UncertainValue):
        exchange.amount = amount.mean
        exchange.uncertainty_type = "interval" if amount.is_uncertain else "none"
        if amount.is_uncertain:
            exchange.minimum = amount.min
            exchange.maximum = amount.max

    exchange.save()
    if flow_data is not None:
        Transport.objects.create(
            production_line=line,
            product=input_product,
            distance=flow_data["transport_km"],
            mode=flow_data["transport_mode"],
        )

@transaction.atomic
def build_supply_chain(exp: dict, created_by: User | None = None, name_prefix: str = "") -> int:
    """Convert welding setup data to a production line.
    The operator is a Company instance, or None for an unknown company.
    Without scrap_rate (PD data), no scrap is assumed; without pre- or
    post-processes, none are added. `name_prefix` is put before the names
    of the created product and production line.
    """
    if created_by is None or not created_by.is_authenticated:
        raise PermissionDenied(
            "An authenticated user is required to create a supply chain."
        )
    if exp["weld_speed"] <= 0:
        raise ValueError("weld_speed must be greater than zero.")

    operator = exp.get("operator") or get_unknown_company()
    # A facility is unique by (country, address, operator): reuse it
    facility, _ = Facility.objects.get_or_create(
        operator=operator,
        country=exp["country"],
        address=operator.address,
    )

    # Create the output product
    product = ProductModel.objects.create(
        name=f"{name_prefix}Welded product for experiment {exp['experiment_id']}",
        unit="pcs",
    )
    line = ProductionLine.objects.create(
        name=f"{name_prefix}Weld station experiment {exp['experiment_id']}",
        final_product=product,
        facility=facility,
        created_by=created_by,
    )
    process = Process.objects.create(
        name="Laser welding",
        production_line=line,
        functional_flow=product,
        facility=facility,
        amount=1 - exp.get("scrap_rate", 0),
    )

    # Create the material inputs
    for material in exp["materials"]:
        add_input(
            process,
            line,
            material["name"],
            "kg",
            material["weight"],
            "prod",
            flow_data=material,
        )

    # Create the consumables
    processing_time = exp["weld_length"] / exp["weld_speed"]
    unit_conversion = {
        "kg": ("kg", 1.0),
        "g":  ("kg", 1e-3),
        "mg": ("kg", 1e-6),
        "m3": ("m3", 1.0),
        "L":  ("m3", 1e-3),
        "l":  ("m3", 1e-3),
    }
    seconds_per_time = {"h": 3600, "min": 60, "s": 1}
    for consumable in exp["consumables"]:
        try:
            quantity_unit, time_unit = consumable["unit"].split("/")
            product_unit, qnt_factor = unit_conversion[quantity_unit]
            time_factor = seconds_per_time[time_unit]
        except (KeyError, ValueError) as exc:
            raise ValueError(
                f"Unsupported consumable unit: {consumable['unit']!r}."
            ) from exc

        amount = (
            consumable["flow_rate"] * qnt_factor * processing_time / time_factor
        )
        add_input(
            process,
            line,
            consumable["name"],
            product_unit,
            amount,
            "cons",
            flow_data=consumable,
        )

    # Create the electricity input
    cycle_time = exp.get("cycle_time", processing_time)
    electricity = (
        processing_time * exp["laser_power_kw"] / (exp["laser_efficiency"] / 100)
        + cycle_time * exp["welding_station_power_kw"]
    ) / 3600
    add_input(
        process,
        line,
        f"Electricity, low voltage, grid mix {exp['country']}",
        "kWh",
        electricity,
        "ener",
    )

    # Connect to pre-/post-processes
    for step in (*exp.get("preprocesses", ()), *exp.get("postprocesses", ())):
        add_input(
            process,
            line,
            f"{step['name']} service",
            "min",
            step["time"],
            "serv",
        )

    return line.pk


# -----------------------------------
# LCA of a welding supply chain
# -----------------------------------
# Brightway is imported inside the functions: importing it is slow, and the
# API views that only build supply chains do not need it.

LINKS_PATH = Path(__file__).resolve().parent / "data" / "background_links.json"
GWP_METHOD = "climate change"


def load_background_links() -> dict:
    """{database name: {input name or pattern: spec}}, see the file."""
    with open(LINKS_PATH, encoding="utf-8") as f:
        return json.load(f)["databases"]


def select_background_database(databases) -> str:
    """The first of `databases` that is installed and whose biosphere the
    selected impact methods use (else their emissions would count as zero).
    Brightway's project must be set."""
    import bw2data as bwd
    from dpp import lca as dpp_lca

    installed = [db for db in databases if db in bwd.databases]
    if not installed:
        raise dpp_lca.DppDataError(
            f"None of the background databases in {LINKS_PATH.name} is installed: "
            f"{', '.join(databases)}."
        )
    biosphere = dpp_lca._method_biosphere(gwp_method())
    for db in installed:
        if biosphere in bwd.databases[db].get("depends", []):
            return db
    return installed[0]


# Brightway unit names to the unit names of dpp products
BW_UNITS = {
    "kilogram": "kg", "kilowatt hour": "kWh", "cubic meter": "m3",
    "megajoule": "MJ", "minute": "min", "hour": "h", "unit": "pcs",
}


def _convert_exchange(exchange, product, factor: float) -> None:
    """Move `exchange` to `product`, multiplying its amounts by `factor`."""
    exchange.product = product
    exchange.amount *= factor
    for field in ("minimum", "maximum"):
        value = getattr(exchange, field, None)
        if value is not None:
            setattr(exchange, field, value * factor)
    exchange.save()


def _link_spec(name: str, links: dict) -> dict | None:
    if name in links:
        return links[name]
    for pattern, spec in links.items():
        if fnmatch.fnmatchcase(name, pattern):
            return spec
    return None


_ACTIVITY_INDEX: dict[str, dict[str, list]] = {}


def _activities_named(db_name: str, name: str) -> list:
    """Activities of a database by lower-case name. The index is built once
    per process: a scan of a large database takes many seconds."""
    import bw2data as bwd
    if db_name not in _ACTIVITY_INDEX:
        index = {}
        for act in bwd.Database(db_name):
            index.setdefault(act["name"].lower(), []).append(act)
        _ACTIVITY_INDEX[db_name] = index
    return _ACTIVITY_INDEX[db_name].get(name.lower(), [])


def _find_activity(db_name: str, spec: dict, country: str):
    """The Brightway activity for a link spec: by code, or by exact name
    (case-insensitive) in the first location of spec["locations"] that has it.
    "{country}" in a location is replaced by the facility country."""
    import bw2data as bwd
    if spec.get("code"):
        return bwd.Database(db_name).get(spec["code"])
    candidates = _activities_named(db_name, spec["name"])
    if spec.get("reference product"):
        product = spec["reference product"].lower()
        candidates = [a for a in candidates if a.get("reference product", "").lower() == product]
    for location in spec.get("locations", [None]):
        location = location.format(country=country) if location else None
        found = [a for a in candidates if location is None or a.get("location") == location]
        if found:
            return found[0]
    return None


def link_background_processes(line) -> None:
    """Give every input of the line that no process makes a background
    (Brightway) process, using dss/data/background_links.json.

    If another product is already linked to the same background activity,
    the exchange is moved to that product (a background process makes one
    product). Raises DppDataError listing the inputs that have no link.
    """
    from dpp import lca as dpp_lca
    from dpp.models import BackgroundProcess

    dpp_lca.setup_project()  # Select the Brightway project before searching it
    config = load_background_links()
    db_name = select_background_database(config)
    links = config[db_name]
    country = str(line.facility.country) if line.facility else "GLO"
    missing = []
    exchanges = ProductExchange.objects.filter(process_id__in=line.bop.values("pk"), direction="in")
    for exchange in exchanges.select_related("product"):
        product = exchange.product
        if hasattr(product, "manufacturing_info") or hasattr(product, "produced_by"):
            continue
        model = ProductModel.objects.filter(pk=product.pk).first()
        name = model.name if model else str(product)
        spec = _link_spec(name, links)
        activity = _find_activity(db_name, spec, country) if spec else None
        if activity is None:
            missing.append(name)
            continue
        unit = model.unit if model else ""
        activity_unit = BW_UNITS.get(activity.get("unit", ""), activity.get("unit", ""))
        if activity_unit and unit and activity_unit != unit:
            if not spec.get("factor"):
                raise dpp_lca.DppDataError(
                    f"'{name}' is in {unit}, but its background process "
                    f"'{activity['name']}' produces {activity_unit}. Add a 'factor' "
                    f"or link another process in {LINKS_PATH.name}."
                )
            # Convert the exchange to a product in the unit of the activity
            product, _ = ProductModel.objects.get_or_create(name=name, unit=activity_unit)
            _convert_exchange(exchange, product, spec["factor"])
            Transport.objects.filter(production_line=line, product_id=model.pk).update(product=product)
            if hasattr(product, "manufacturing_info"):
                continue  # Linked before
        database = db_name
        existing = BackgroundProcess.objects.filter(database=database, db_code=activity["code"]).first()
        if existing is not None:
            exchange.product = existing.functional_flow
            exchange.save(update_fields=["product"])
            Transport.objects.filter(production_line=line, product=product).update(
                product=existing.functional_flow
            )
        else:
            BackgroundProcess.objects.create(
                name=activity["name"][:100], functional_flow=product, amount=1,
                database=database, db_code=activity["code"],
                type="dss", tags="dss background link",
            )
    if missing:
        raise dpp_lca.DppDataError(
            "No background process is known for: " + ", ".join(sorted(set(missing))) +
            f". Add them to dss/data/{LINKS_PATH.name}."
        )


def gwp_method(family: str = "EF v3.1") -> tuple:
    from dpp import lca as dpp_lca
    methods = dpp_lca.filter_methods(dpp_lca.select_methods(family), family, [GWP_METHOD])
    if not methods:
        raise RuntimeError(f"No '{GWP_METHOD}' method in {family}.")
    return methods[0]


def welding_process_gwp(line) -> float:
    """Global warming potential (kg CO2-eq) of the welding process alone,
    per weld: its electricity and consumables, without materials and
    pre-/post-processes. Uses the same background processes as the
    supply chain LCA, so call link_background_processes first."""
    import bw2data as bwd
    from bw2calc import LCA
    from dpp import lca as dpp_lca
    from dpp.models import BackgroundProcess

    dpp_lca.setup_project()
    process = line.bop.get(functional_flow_id=line.final_product_id)
    demand = {}
    for exchange in ProductExchange.objects.filter(
        process=process, direction="in", type__in=("ener", "cons")
    ):
        supplier = getattr(exchange.product, "manufacturing_info", None)
        background = BackgroundProcess.objects.filter(pk=getattr(supplier, "pk", None)).first()
        if background is None or not background.database:
            raise dpp_lca.DppDataError(f"'{exchange.product}' has no background process.")
        activity = bwd.get_activity((background.database, background.db_code))
        # As in dpp.lca.convert_dpp_to_brightway: the amount is in activity units
        demand[activity] = demand.get(activity, 0) + exchange.amount
    if not demand:
        return 0.0
    lca = LCA(demand, method=gwp_method())
    lca.lci()
    lca.lcia()
    return float(lca.score)


def supply_chain_lca(line, methods=None) -> dict[str, float]:
    """LCA of 1 unit of the line's final product. Links background processes,
    aggregates the production line and calculates `methods` (indicator names;
    None for all). Returns {indicator name (lower case): score}."""
    from dpp import lca as dpp_lca
    from dpp.models import SustainabilityScore

    link_background_processes(line)
    # Inputs without transport data (electricity, services) are not transported
    inputs = ProductExchange.objects.filter(process_id__in=line.bop.values("pk"), direction="in")
    for product_id in inputs.values_list("product_id", flat=True).distinct():
        Transport.objects.get_or_create(
            production_line=line, product_id=product_id, defaults={"distance": 0},
        )
    line.aggregate_production()
    evaluation = dpp_lca.create_supply_chain_lca(line.final_product, methods=methods)
    return {
        score.impact_indicator.method.lower(): score.impact_value
        for score in SustainabilityScore.objects.filter(evaluation=evaluation)
        .select_related("impact_indicator")
    }


def delete_supply_chain(line) -> bool:
    """Delete a supply chain made by build_supply_chain: the production line,
    its final product and aggregated process, and its Brightway database.
    Lines with a publisher (DPPs may exist) are kept. Returns whether deleted."""
    from dpp.models import ManufacturingProcess

    if hasattr(line, "publisher"):
        return False
    product_id = line.final_product_id
    product = ProductModel.objects.filter(pk=product_id).first()
    db_name = f"dpp_{product.name}_{product_id}" if product else None
    try:
        with transaction.atomic():
            line.delete()
            ManufacturingProcess.objects.filter(functional_flow_id=product_id).delete()
            if product:
                product.delete()
    except (ProtectedError, RestrictedError):
        return False  # The product is used elsewhere
    if db_name:
        try:
            import bw2data as bwd
            if db_name in bwd.databases:
                del bwd.databases[db_name]
        except Exception:  # Brightway not set up: nothing to remove
            pass
    return True
