"""Import welding experiments and weld stations from JSON files.

Run with `python manage.py runscript welding_imports`.
By default, reads experiment_data.json and weld_station_data.json from
settings.DATA_DIR (init_data/). Other files can be given as arguments:
    python manage.py runscript welding_imports --script-args exp.json stations.json

Each file holds a JSON list of objects in the API format: one object is
the request body of POST /dss/experiment/create/ or
POST /dss/welding-station/create/ respectively, and is validated by the
same serializer. Each station's manufacturer is created as a new Company.

All entries are validated before anything is saved; one invalid entry
rolls back the whole import.
"""
import json
import logging
from pathlib import Path

from django.conf import settings
from django.db import transaction
from rest_framework.serializers import Serializer

from dss.models import Experiment
from dss.serializers import ExperimentSerializer, WeldStationSerializer

logger = logging.getLogger(__name__)


def load_records(path: Path) -> list[dict]:
    """Read a JSON file holding a list of objects."""
    with open(path, encoding="utf-8") as f:
        records = json.load(f)
    if not isinstance(records, list):
        raise ValueError(f"{path.name}: expected a JSON list of objects.")
    return records


def check_experiment_ids(path: Path, records: list[dict]):
    """experimentId is the primary key: it must be new and unique."""
    ids = [rec.get("experimentId") for rec in records]
    duplicates = {i for i in ids if ids.count(i) > 1}
    if duplicates:
        raise ValueError(f"{path.name}: duplicate experimentId values {duplicates}.")
    existing = set(
        Experiment.objects.filter(pk__in=ids).values_list("pk", flat=True)
    )
    if existing:
        raise ValueError(
            f"{path.name}: experimentId values already in the database: {existing}."
        )


def import_records(path: Path, serializer_class: type[Serializer]) -> list:
    """Validate all records in `path` with `serializer_class`, then save them."""
    records = load_records(path)
    serializer = serializer_class(data=records, many=True)
    if not serializer.is_valid():
        errors = serializer.errors  # list per entry, or {index: errors}
        if isinstance(errors, list):
            errors = dict(enumerate(errors))
        lines = "\n".join(
            f"  entry {i}: {json.dumps(err)}"  # ErrorDetail is a str subclass
            for i, err in errors.items() if err
        )
        raise ValueError(f"{path.name} contains invalid entries:\n{lines}")

    objs = serializer.save()
    logger.info(f"Imported {len(objs)} records from {path.name}.")
    return objs


@transaction.atomic
def run(*args):
    experiment_json = Path(args[0]) if len(args) > 0 else settings.DATA_DIR / "experiment_data.json"
    station_json = Path(args[1]) if len(args) > 1 else settings.DATA_DIR / "weld_station_data.json"

    check_experiment_ids(experiment_json, load_records(experiment_json))
    import_records(experiment_json, ExperimentSerializer)
    import_records(station_json, WeldStationSerializer)
