# Example platform requests (synthetic)

Synthetic requests in the shape the Lasers4MaaS platform sends to the decision
support API, for the battery cooling plate use case. The numbers are invented
for testing and demonstration; they are not measurements.

| File | Endpoint | Role |
| --- | --- | --- |
| `pd_experiments.json` | `POST /dss/experiments/` | Process developer: compare four welding experiments |
| `pd_experiment_single.json` | `POST /dss/experiment/` | Process developer: KPIs of one experiment |
| `kam_experiments.json` | `POST /dss/experiment/create/` (one object per request) | Key account manager, step 1: store three experiments |
| `kam_welding_stations.json` | `POST /dss/welding-station/create/` (one object per request) | Key account manager, step 2: store three welding stations |
| `kam_welding_setups.json` | `POST /dss/welding-stations/` | Key account manager, step 3: compare three (experiment, station) setups |
| first entry of `kam_welding_setups.json` | `POST /dss/welding-setup/` | Key account manager: KPIs of one setup (requires a logged-in user) |

A welding setup refers to a stored experiment by its `experimentId` and to a
stored station by the `id` that `POST /dss/welding-station/create/` returned.
The station IDs in `kam_welding_setups.json` (1, 2, 3) are those of an empty
database; replace them with the returned IDs otherwise. A station's `maxPowerkW`
must be above the experiment's `laserPowerkW`.

Units: `weldLength` in mm, `weldSpeed` in mm/s, powers in kW, `cycleTime` in s,
`maintenanceCosts` in €/year, material `weight` in kg per product, `transport_km`
in km. Consumable and material names must match `init_data/material_data.csv`;
country codes follow Eurostat (`UK`, `EL`), as in `init_data/country_data.csv`.

Try one from the command line (development server running):

    # Process developer: compare experiments
    curl -X POST http://127.0.0.1:8000/dss/experiments/ \
         -H "Content-Type: application/json" \
         -d @dss/examples/pd_experiments.json

    # Key account manager: compare welding setups. First store the experiments
    # and stations (steps 1 and 2 above), and check the station IDs.
    curl -X POST http://127.0.0.1:8000/dss/welding-stations/ \
         -H "Content-Type: application/json" \
         -d @dss/examples/kam_welding_setups.json
