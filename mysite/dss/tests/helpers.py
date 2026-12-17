"""Shared payloads and factories for the dss tests."""
from django.contrib.auth.models import User
from django.test import override_settings

from mysite.utils import UncertainValue

from ..models import Experiment, WeldingSetup, WeldStation
from ..serializers import ExperimentSerializer, WeldStationSerializer


def uncertain_mapping(values):
    return {
        key: value if isinstance(value, UncertainValue)
        else UncertainValue(*value) if isinstance(value, (tuple, list))
        else UncertainValue(value)
        for key, value in values.items()
    }


# API payloads (camelCase) for experiments and weld stations
TEST_EXPERIMENT = {
    "experimentId": 402,
    "weldLength": 600,
    "weldSpeed": 3,
    "country": "NL",
    "laserPowerkW": 5,
    "consumables": [
        {"name": "Argon", "flowRate": 10, "unit": "L/min", "transport_km": 100},
    ],
    "materials": [
        {"name": "Steel sheets", "weight": 4, "transport_km": 200},
    ],
    "qualityParameters": [
        {"name": "strength", "value": 10, "target": "max"},
    ],
}


TEST_STATION = {
    "maxPowerkW": 8,
    "weldingStationPowerkW": 1,
    "maintenanceCosts": 100,
    "recyclability": "high",
    "productivity": [
        {"name": "efficiency", "value": "high", "target": "max"},
    ],
    "operator": {
        "name": "Example Manufacturer GmbH",
        "country": "DE",
        "address": "Industrieweg 1",
        "website": "https://example.com",
        "vat_number": "DE812345678",
        "legal_documents": {},
    },
}


def create_experiment(**overrides) -> Experiment:
    serializer = ExperimentSerializer(data={**TEST_EXPERIMENT, **overrides})
    serializer.is_valid(raise_exception=True)
    return serializer.save()


def create_station(**overrides) -> WeldStation:
    serializer = WeldStationSerializer(data={**TEST_STATION, **overrides})
    serializer.is_valid(raise_exception=True)
    return serializer.save()


# Operation data of a welding setup (API payload)
TEST_SETUP = {"cycleTime": 250, "scrapRate": 0.1, "recyclability": "high"}


def setup_payload(experiment, station, **overrides) -> dict:
    return {"experiment": experiment.pk, "station": station.pk,
            **TEST_SETUP, **overrides}


def make_setup(experiment, station, **overrides) -> WeldingSetup:
    """Unsaved WeldingSetup with the TEST_SETUP data (snake_case fields)."""
    fields = {"cycle_time": 250, "scrap_rate": 0.1, **overrides}
    return WeldingSetup(experiment=experiment, station=station, **fields)


SYNC = override_settings(DSS_SYNC_CALCULATION=True, DSS_RUN_LCA=False)


def make_user(name="pd-user") -> User:
    return User.objects.create_user(username=name, password="secret-pass-123")
