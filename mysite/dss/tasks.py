"""Calculation of a DSS session's decision matrix (UI step 3), run in a
background thread: KPIs (3a), supply chain (3b) and LCA (3c) per alternative.

Progress is stored on McdaSession.progress, so the browser can poll it.
A thread dies with its process (e.g. when runserver reloads); the status
view reports such a calculation as stalled when its progress is not
updated for STALL_MINUTES.
"""
import logging
import threading
from datetime import timedelta

from django.conf import settings
from django.db import close_old_connections
from django.utils import timezone

from .catalogue import (
    GWP_METHOD, alternative_has_value, entries_by_key, resolve_dpp_value,
)
from .kpi_calc import calculate_experiment_kpis, pd_kpi_input
from .models import McdaSession

logger = logging.getLogger(__name__)

# Brightway keeps its current project in global state: one LCA at a time
BRIGHTWAY_LOCK = threading.Lock()
STALL_MINUTES = 10
PROCESS_GWP_KPI = "Process carbon footprint"
PRODUCT_GWP_KPI = "Product carbon footprint"


class CalculationError(Exception):
    """A problem the user can solve; its message is shown as is."""


def _set_progress(session, done: int, message: str, **extra) -> None:
    session.progress = {
        **session.progress, **extra,
        "done": done, "message": message, "updated": timezone.now().isoformat(),
    }
    session.save(update_fields=["progress"])


def is_stalled(session) -> bool:
    """Whether a calculation is marked running, but its thread seems gone."""
    if session.status != McdaSession.Status.CALCULATING:
        return False
    updated = session.progress.get("updated")
    if not updated:
        return True
    last = timezone.datetime.fromisoformat(updated)
    return timezone.now() - last > timedelta(minutes=STALL_MINUTES)


def start_calculation(session) -> None:
    """Mark the session as calculating and start the calculation in a thread.
    With settings.DSS_SYNC_CALCULATION (tests), run it in this thread."""
    total = session.alternatives.count()
    session.status = McdaSession.Status.CALCULATING
    session.error_message = ""
    session.progress = {"done": 0, "total": total, "message": "Starting", "warnings": [],
                        "updated": timezone.now().isoformat()}
    session.save(update_fields=["status", "error_message", "progress"])
    if getattr(settings, "DSS_SYNC_CALCULATION", False):
        run_calculation(session.pk)
        return
    threading.Thread(
        target=_thread_main, args=(session.pk,), daemon=True,
        name=f"dss-calculation-{session.pk}",
    ).start()


def _thread_main(session_pk: int) -> None:
    close_old_connections()
    try:
        run_calculation(session_pk)
    finally:
        close_old_connections()


def run_calculation(session_pk: int) -> None:
    from dpp.lca import DppDataError  # loads Brightway (slow)
    session = McdaSession.objects.get(pk=session_pk)
    try:
        calculate_session(session)
        session.status = McdaSession.Status.CALCULATED
        session.error_message = ""
    except Exception as e:
        logger.exception("DSS calculation of session %s failed", session.token)
        readable = isinstance(e, (CalculationError, DppDataError))
        session.status = McdaSession.Status.FAILED
        session.error_message = str(e) if readable else f"{type(e).__name__}: {e}"
    session.save(update_fields=["status", "error_message"])


def kpi_input(alternative, role: str) -> dict:
    """Input of calculate_experiment_kpis and build_supply_chain for one alternative."""
    if role == "kam":
        return alternative.setup.as_kpi_input()
    return pd_kpi_input(alternative.experiment.as_kpi_input())


def _jsonable(value):
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    try:
        return float(value)
    except (TypeError, ValueError):
        return value


def calculate_session(session) -> None:
    """Fill DecisionMatrix.kpis and .values of all alternatives of `session`."""
    # Import LCA functions: loads Brightway (slow)
    from .lca import build_supply_chain, delete_supply_chain, supply_chain_lca, welding_process_gwp

    role = session.role
    alternatives = list(session.alternatives.select_related("experiment", "setup__station", "production_line"))
    criteria = list(session.criteria)
    catalogue = entries_by_key(role, alternatives)

    lca_criteria = [c for c in criteria if c.source == "lca"]
    needs_chain = (
        role == "kam"
        or getattr(settings, "DSS_RUN_LCA", True)
        or any(c.source == "dpp" for c in criteria)
    )
    # PD: only global warming; KAM: all indicators (also used for the DPP)
    methods = None if role == "kam" else [GWP_METHOD]
    prefix = f"DSS {str(session.token)[:8]}: "
    warnings = []

    for i, alt in enumerate(alternatives):
        _set_progress(session, i, f"{alt.name}: calculating KPIs")
        data = kpi_input(alt, role)
        try:
            kpis = calculate_experiment_kpis(data, role)
        except (RuntimeError, ZeroDivisionError, KeyError) as e:
            raise CalculationError(f"{alt.name}: cannot calculate the KPIs ({type(e).__name__}: {e}).") from e

        line = alt.production_line
        if needs_chain:
            _set_progress(session, i, f"{alt.name}: creating the supply chain model")
            if line is not None:
                delete_supply_chain(line)
            line = build_supply_chain(data, session.user, name_prefix=prefix)
            alt.production_line = line

        scores = {}
        if lca_criteria or getattr(settings, "DSS_RUN_LCA", True):
            _set_progress(session, i, f"{alt.name}: life cycle assessment (this can take a while)")
            try:
                with BRIGHTWAY_LOCK:
                    scores = supply_chain_lca(line, methods)
                    kpis[PROCESS_GWP_KPI] = welding_process_gwp(line)
                if role == "kam" and GWP_METHOD in scores:
                    kpis[PRODUCT_GWP_KPI] = scores[GWP_METHOD]
            except Exception as e:
                if lca_criteria:
                    raise
                # Only the carbon footprint KPIs need the LCA: keep the KPI estimates
                logger.warning("LCA of %s failed: %s", alt.name, e)
                warnings.append(
                    f"{alt.name}: LCA failed, so the carbon footprints are estimates "
                    f"from country data. ({e})"
                )

        old_values = alt.values or {}
        values = {}
        for criterion in criteria:
            if not alternative_has_value(criterion, alt):
                # Entered by the user in the performance matrix (step 3); may be missing yet
                value = old_values.get(criterion.name)
                if value is not None:
                    values[criterion.name] = value
                continue
            elif criterion.source == "kpi":
                value = kpis.get(criterion.name)
            elif criterion.source == "lca":
                value = scores.get(criterion.key.removeprefix("lca:"))
            elif criterion.source == "dpp":
                entry = catalogue.get(criterion.key)
                value = resolve_dpp_value(entry, line) if entry and line else None
            else:
                value = old_values.get(criterion.name)
            if value is None:
                raise CalculationError(
                    f"{alt.name} has no value for '{criterion.name}': "
                    f"deselect the criterion in step 2."
                )
            values[criterion.name] = _jsonable(value)
        alt.kpis = {name: _jsonable(value) for name, value in kpis.items()}
        alt.values = values
        alt.save(update_fields=["kpis", "values", "production_line"])

    _set_progress(session, len(alternatives), "Done", warnings=warnings)


def delete_session_supply_chains(session) -> None:
    """Remove the supply chains made for a session (not those with a DPP publisher)."""
    from .lca import delete_supply_chain  # Import here: loads Brightway (slow)
    for alt in session.alternatives.exclude(production_line=None).select_related("production_line"):
        delete_supply_chain(alt.production_line)
