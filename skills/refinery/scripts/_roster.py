"""Read model families from the user's schema 2 roster."""
import json
import os


def roster_path():
    configured = os.environ.get('REFINERY_USER_CONFIG') or '~/.config/refinery/roster.json'
    return os.path.abspath(os.path.expanduser(configured))


def _reject_json_constant(value):
    raise ValueError(f'invalid JSON constant {value}')


def model_family(model, path=None):
    """Return the single family that lists the trimmed model, or 'unknown'."""
    if not isinstance(model, str) or not model.strip():
        return 'unknown'
    try:
        with open(roster_path() if path is None else path, encoding='utf-8') as f:
            roster = json.load(f, parse_constant=_reject_json_constant)
    except (OSError, ValueError, RecursionError):
        return 'unknown'
    if not isinstance(roster, dict) or type(roster.get('schema_version')) is not int or roster['schema_version'] != 2:
        return 'unknown'
    families = roster.get('families')
    if not isinstance(families, dict):
        return 'unknown'

    model = model.strip()
    matches = []
    for label, members in families.items():
        if not label.strip() or label == 'unknown' or not isinstance(members, list):
            return 'unknown'
        try:
            label.encode('utf-8')
        except UnicodeEncodeError:
            return 'unknown'
        if any(not isinstance(member, str) or not member.strip() for member in members):
            return 'unknown'
        if model in members:
            matches.append(label)
    return matches[0] if len(matches) == 1 else 'unknown'
