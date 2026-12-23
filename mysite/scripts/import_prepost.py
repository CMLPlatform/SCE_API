"""(Re)import the pre- and post-process LCA data into Brightway and the dpp app.

Run with `python manage.py runscript import_prepost`.

Reads init_data/prepostprocess_data.pkl: Brightway activities per minute of
treatment, one per process and base material ("pickling for steel"), with
keys stored as stringified tuples "('Pre_and_Post_processes', 'pickling_steel')".
Rewrites the Brightway database and creates or updates the matching
BackgroundProcess records (dpp.lca.create_background_processes). The same
step runs in scripts/data_imports.py, with all other initial data.
"""
import ast
import pickle

from django.conf import settings

import dpp.lca as lca

DATA_FILE = settings.DATA_DIR / "prepostprocess_data.pkl"


def run(*args):
    with open(DATA_FILE, "rb") as f:
        data = pickle.load(f)
    data = {ast.literal_eval(key) if isinstance(key, str) else key: value for key, value in data.items()}
    lca.create_background_processes(data)
    units = sorted({activity["unit"] for activity in data.values()})
    databases = sorted({key[0] for key in data})
    print(f"Imported {len(data)} activities into {', '.join(databases)} (units: {', '.join(units)}).")
