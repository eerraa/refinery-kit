"""Install an isolated roster for tests that record or look up model families."""
import importlib.util
import json
import os
from pathlib import Path
from unittest import mock


FAMILIES = {
    'azurel': ['m01', 'm02', 'm03', 'm04', 'm05'],
    'brinel': ['m11', 'm12'],
    'cirrel': ['m21', 'm22', 'm23', 'm24', 'm25'],
    'dunel': ['m31'],
    'emberel': ['m41', 'm42'],
    'fernal': ['m51', 'm52', 'm53'],
    'glasel': ['m61'],
    'havel': ['m71'],
}
MODEL_FAMILIES = {model: family for family, models in FAMILIES.items() for model in models}


def use_roster(test, directory, roster=None):
    path = Path(directory, 'roster.json')
    if roster is None:
        roster = {'schema_version': 2, 'families': FAMILIES}
    path.write_text(json.dumps(roster), encoding='utf-8')
    patch = mock.patch.dict(os.environ, {'REFINERY_USER_CONFIG': str(path)})
    patch.start()
    test.addCleanup(patch.stop)
    return path


def load_roster_module():
    script = Path(__file__).resolve().parents[1] / 'skills' / 'refinery' / 'scripts' / '_roster.py'
    spec = importlib.util.spec_from_file_location('_refinery_roster_test', script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
