"""Read model families and reviewers from the user's schema 2 roster."""
import json
import os


def roster_path():
    configured = os.environ.get('REFINERY_USER_CONFIG') or '~/.config/refinery/roster.json'
    return os.path.abspath(os.path.expanduser(configured))


def _reject_json_constant(value):
    raise ValueError(f'invalid JSON constant {value}')


def _read_roster(path=None):
    try:
        with open(roster_path() if path is None else path, encoding='utf-8') as f:
            roster = json.load(f, parse_constant=_reject_json_constant)
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(roster, dict) or type(roster.get('schema_version')) is not int or roster['schema_version'] != 2:
        return {}
    return roster


def _family_table(roster):
    families = roster.get('families')
    if not isinstance(families, dict):
        return {}

    for label, members in families.items():
        if not label.strip() or label == 'unknown' or not isinstance(members, list):
            return {}
        try:
            label.encode('utf-8')
        except UnicodeEncodeError:
            return {}
        if any(not isinstance(member, str) or not member.strip() for member in members):
            return {}
    return families


def _family_for_model(model, families):
    matches = [label for label, members in families.items() if model in members]
    return matches[0] if len(matches) == 1 else 'unknown'


def model_family(model, path=None):
    """Return the single family that lists the trimmed model, or 'unknown'."""
    if not isinstance(model, str) or not model.strip():
        return 'unknown'
    return _family_for_model(model.strip(), _family_table(_read_roster(path)))


def run_roster(lead_model):
    """Read the Lead's family and whether the roster has exactly one usable label together."""
    families = _family_table(_read_roster())
    return _family_for_model(lead_model, families), len(families) == 1


def reviewer_models(harness, path):
    """Return the active host's distinct, trimmed reviewer strings in roster order."""
    entries = _read_roster(path)
    for key in ('harnesses', harness, 'roles', 'reviewers'):
        entries = entries.get(key) if isinstance(entries, dict) else None
    if not isinstance(entries, list):
        return []
    field = 'provider' if harness == 'paseo' else 'model'
    models = (entry.get(field) for entry in entries if isinstance(entry, dict))
    return list(dict.fromkeys(model.strip() for model in models if isinstance(model, str) and model.strip()))
