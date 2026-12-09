#!/usr/bin/env python3
"""Trusted governance loader, trusted-hook byte snapshotting, and config helpers."""
import contextlib
import io
import json
import os
import re

from _fs import fail, sha256_bytes
from _git import git_diff_names_no_renames, glob_match, run_git, run_git_bytes

JOURNAL_FILENAME = '.promote.journal.json'
ALLOWED_HOOK_EXTS = frozenset(('.py', '.ps1', '.sh'))


def state_dir_of(primary):
    return os.path.join(primary, '.refinery', 'state')


def resolve_worktrees_dir(primary, cfg):
    raw = str(cfg.get('worktrees_dir') or '.refinery/worktrees').strip()
    return os.path.realpath(raw if os.path.isabs(raw) else os.path.join(primary, raw))


def configured_slots(cfg):
    workers = list(cfg.get('worker_slots') or ['w1', 'w2'])
    seen = {}
    for n in workers:
        low = n.lower()
        if low in seen:
            fail(f'case-colliding configured slots {seen[low]!r} and {n!r}')
        seen[low] = n
    return workers


def validate_protected_branches(cfg):
    pb = cfg.get('protected_branches')
    if pb is None:
        default_br = str(cfg.get('default_branch') or 'main')
        integ_br = str(cfg.get('integration_branch') or default_br)
        return [default_br] if integ_br.lower() != default_br.lower() else []
    if not isinstance(pb, list) or not all(isinstance(x, str) and x.strip() for x in pb):
        fail('config.json protected_branches must be a list of non-empty branch names')
    return [x.strip() for x in pb]


def gate_at_submit_enabled(cfg):
    checks = cfg.get('checks')
    if checks is None:
        return True
    if not isinstance(checks, dict):
        fail('config.json checks must be a JSON object')
    if 'gate_at_submit' not in checks:
        return True
    val = checks['gate_at_submit']
    if not isinstance(val, bool):
        fail(f'config.json checks.gate_at_submit must be a JSON boolean (got {val!r})')
    return val


LANES = ('light', 'strict')
POLICY_KEYS = frozenset(('default_lane', 'strict_paths', 'light_paths', 'light_max_lines', 'max_unreviewed',
                         'targets_minutes'))
DEFAULT_MAX_UNREVIEWED = 8


def policy_of(cfg):
    """Return the validated adaptive policy, or None when the trusted config has none (then every change is strict).

    Unknown keys are refused, so a misspelt strict_paths never loosens the route.
    """
    policy = cfg.get('policy')
    if policy is None:
        return None

    def bad(msg):
        fail(f'config.json policy {msg}')
    if not isinstance(policy, dict):
        bad('must be a JSON object')
    unknown = sorted(set(policy) - POLICY_KEYS)
    if unknown:
        bad(f"has unknown key(s): {', '.join(unknown)}")
    lane = policy.get('default_lane', 'light')
    if lane not in LANES:
        bad(f'default_lane must be light or strict (got {lane!r})')
    paths = policy.get('strict_paths', [])
    if not isinstance(paths, list) or not all(isinstance(g, str) and g.strip() for g in paths):
        bad('strict_paths must be a list of non-empty globs')
    light_paths = policy.get('light_paths', [])
    if not isinstance(light_paths, list) or not all(isinstance(g, str) and g.strip() for g in light_paths):
        bad('light_paths must be a list of non-empty globs')
    max_lines = policy.get('light_max_lines')
    if max_lines is not None and (type(max_lines) is not int or max_lines < 1):
        bad('light_max_lines must be a positive integer or null')
    max_unreviewed = policy.get('max_unreviewed', DEFAULT_MAX_UNREVIEWED)
    if type(max_unreviewed) is not int or max_unreviewed < 1:
        bad('max_unreviewed must be a positive integer')
    targets = policy.get('targets_minutes', {})
    if not isinstance(targets, dict) or any(k not in LANES or type(v) is not int or v < 1 for k, v in targets.items()):
        bad('targets_minutes must map light and strict to positive integers')
    return {'default_lane': lane, 'strict_paths': list(paths), 'light_paths': list(light_paths),
            'light_max_lines': max_lines, 'max_unreviewed': max_unreviewed, 'targets_minutes': dict(targets)}


def strict_path_of(primary, cfg, policy, base, sha):
    """Return why a path changed in base..sha belongs to the strict lane, or None."""
    globs = cfg.get('gate_definition_globs')
    globs = [g for g in globs if isinstance(g, str)] if isinstance(globs, list) else []
    globs += policy['strict_paths']
    for path in git_diff_names_no_renames(primary, base, sha):
        shown = path if path.isprintable() else repr(path)
        if path.replace('\\', '/').lstrip('/').lower().startswith('.refinery/'):
            return f'{shown} is under .refinery/'
        hit = next((g for g in globs if glob_match(path, g)), None)
        if hit is not None:
            return f'{shown} matches {hit}'
    return None


def lane_of(primary, cfg, base, sha, forced=False):
    """Return (lane, reason) for the commits base..sha. The trusted policy decides from the diff alone.

    The Lead can raise a change to strict (forced) and never lower it. Callers recompute the lane where it
    matters (submit, land, promote) instead of trusting a value in the ledger.
    """
    policy = policy_of(cfg)
    if policy is None:
        return 'strict', 'the trusted config has no policy'
    if forced:
        return 'strict', 'raised by the Lead'
    hit = strict_path_of(primary, cfg, policy, base, sha)
    if hit is not None:
        return 'strict', hit
    cap = policy['light_max_lines']
    # A change that stays within light_paths (tests or documents, say) is light whatever its size. Strict paths won above.
    if cap is not None and policy['light_paths'] and all(
            any(glob_match(path, g) for g in policy['light_paths']) for path in git_diff_names_no_renames(primary, base, sha)):
        cap = None
    if cap is not None:
        stat = run_git(primary, 'diff', '--no-renames', '--ignore-submodules=none', '--numstat', f'{base}..{sha}', check=False)
        if stat.returncode:
            return 'strict', 'the changed lines could not be counted'
        lines = 0
        for row in stat.stdout.splitlines():
            added, removed = (row.split('\t') + ['', ''])[:2]
            if not (added.isdigit() and removed.isdigit()):
                return 'strict', 'a binary file changed and light_max_lines is set'
            lines += int(added) + int(removed)
        if lines > cap:
            return 'strict', f'{lines} changed lines exceed light_max_lines {cap}'
    if policy['default_lane'] == 'strict':
        return 'strict', 'policy default_lane is strict'
    return 'light', 'policy'


def check_regex_value(checks, key):
    value = checks.get(key)
    return None if isinstance(value, str) and not value.strip() else value


def compile_check_regex(checks, key):
    value = check_regex_value(checks, key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f'checks.{key} must be a regex string or null')
    try:
        pattern = re.compile(value, re.M)
    except (re.error, OverflowError, RecursionError) as e:
        raise ValueError(f'invalid checks.{key} {value!r}: {e}') from e
    if key == 'gate_count_regex' and pattern.groups > 1:
        raise ValueError(f'checks.{key} must have at most one capture group')
    return pattern


def gate_timeout_seconds(checks):
    return int(checks.get('gate_timeout_seconds') or 900)


def validate_hook_relpath(rel_path, label='hook'):
    norm = str(rel_path).replace('\\', '/')
    while norm.startswith('./'):
        norm = norm[2:]
    parts = [p for p in norm.split('/') if p]
    if not norm.startswith('.refinery/hooks/') or '..' in parts:
        fail(f'refused: {label} {rel_path!r} must live inside .refinery/hooks/')
    ext = os.path.splitext(norm)[1].lower()
    if ext not in ALLOWED_HOOK_EXTS:
        fail(f'refused: {label} {rel_path!r} extension must be one of {sorted(ALLOWED_HOOK_EXTS)}')
    return norm


def load_trusted_governance(primary, allow_uncommitted_team=False):
    """Load trusted config.json (committed integration/HEAD ref in team mode, primary disk in private mode)."""
    local_cfg = os.path.join(primary, '.refinery', 'config.json')
    tracked_any = [l.strip() for l in run_git(primary, 'ls-files', '--', '.refinery').stdout.splitlines() if l.strip()]
    tracked_cfg = any(p.replace('\\', '/') == '.refinery/config.json' for p in tracked_any)

    if tracked_cfg:
        # Never read uncommitted disk config in team mode: discover integration_branch from committed HEAD first.
        gov_ref = None
        raw_bytes = None
        p_head = run_git_bytes(primary, 'show', 'HEAD:.refinery/config.json', check=False)
        head_bytes = p_head.stdout if p_head.returncode == 0 else None
        probe_branch = None
        if head_bytes is not None:
            try:
                head_cfg = json.loads(head_bytes.decode('utf-8'))
                probe_branch = str(head_cfg.get('integration_branch') or head_cfg.get('default_branch') or '').strip() or None
            except ValueError:
                pass
        if probe_branch:
            p_ref = run_git(primary, 'rev-parse', '--verify', '--quiet', f'refs/heads/{probe_branch}', check=False)
            if p_ref.returncode == 0:
                p_show = run_git_bytes(primary, 'show', f'refs/heads/{probe_branch}:.refinery/config.json', check=False)
                if p_show.returncode == 0:
                    gov_ref = f'refs/heads/{probe_branch}'
                    raw_bytes = p_show.stdout
        if raw_bytes is None and head_bytes is not None:
            gov_ref = 'HEAD'
            raw_bytes = head_bytes
        if raw_bytes is None:
            if allow_uncommitted_team and os.path.isfile(local_cfg):
                with open(local_cfg, 'rb') as f:
                    raw_bytes = f.read()
                gov_ref = 'local-uncommitted'
            else:
                fail('team mode .refinery/config.json is tracked/staged but not committed on integration branch or HEAD')
        try:
            cfg = json.loads(raw_bytes.decode('utf-8'))
        except ValueError as e:
            fail(f'invalid JSON in trusted {gov_ref}:.refinery/config.json ({e})')
        if cfg.get('mode') != 'team':
            fail(f'tracked .refinery/config.json must declare mode="team" (got {cfg.get("mode")!r})')
        return cfg, sha256_bytes(raw_bytes), gov_ref

    if not os.path.isfile(local_cfg):
        fail(f'missing .refinery/config.json in {primary}; run refinery-init first')
    with open(local_cfg, 'rb') as f:
        raw_bytes = f.read()
    try:
        cfg = json.loads(raw_bytes.decode('utf-8'))
    except ValueError as e:
        fail(f'invalid JSON in {local_cfg} ({e})')
    mode = cfg.get('mode')
    if mode == 'private':
        if tracked_any:
            fail(f'private mode refused: .refinery has tracked file(s): {", ".join(tracked_any)}')
        return cfg, sha256_bytes(raw_bytes), 'private-primary'
    if mode == 'team':
        if allow_uncommitted_team:
            return cfg, sha256_bytes(raw_bytes), 'local-uncommitted'
        fail('team mode requires .refinery/config.json to be committed on the integration branch before runtime execution')
    fail(f'unknown .refinery/config.json mode {mode!r}; expected "team" or "private"')


def read_trusted_script(primary, rel_path, gov_ref, label='hook'):
    """Make the trusted-hook checks and read the hook's bytes (primary disk in private mode, trusted commit otherwise)."""
    if not rel_path:
        return None, None
    norm = validate_hook_relpath(rel_path, label=label)
    if gov_ref in ('private-primary', 'local-uncommitted'):
        disk_path = os.path.realpath(os.path.join(primary, *norm.split('/')))
        hooks_root = os.path.realpath(os.path.join(primary, '.refinery', 'hooks'))
        try:
            inside = os.path.commonpath([hooks_root, disk_path]) == hooks_root
        except ValueError:
            inside = False
        if not inside or not os.path.isfile(disk_path):
            fail(f'configured {label} missing or escapes .refinery/hooks/: {rel_path}')
        with open(disk_path, 'rb') as f:
            raw = f.read()
    else:
        proc = run_git_bytes(primary, 'show', f'{gov_ref}:{norm}', check=False)
        if proc.returncode != 0:
            fail(f'configured {label} {norm} not found in trusted {gov_ref}')
        raw = proc.stdout
    return norm, raw


def load_trusted_script(primary, rel_path, gov_ref, state_dir, label='hook'):
    """Read trusted hook bytes and stage into trusted-hooks/<label>-<sha12><ext>."""
    norm, raw = read_trusted_script(primary, rel_path, gov_ref, label)
    if norm is None:
        return None, ''

    hsha = sha256_bytes(raw)
    trusted_dir = os.path.join(state_dir, 'trusted-hooks')
    os.makedirs(trusted_dir, exist_ok=True)
    cached = os.path.join(trusted_dir, f'{label}-{hsha[:12]}{os.path.splitext(norm)[1]}')
    need_write = True
    if os.path.isfile(cached):
        with open(cached, 'rb') as f:
            if sha256_bytes(f.read()) == hsha:
                need_write = False
    if need_write:
        tmp = f'{cached}.{os.getpid()}.tmp'
        with open(tmp, 'wb') as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, cached)
    return cached, hsha


def load_trusted_hooks(primary, cfg, gov_ref, state_dir):
    pp_path, pp_sha = load_trusted_script(primary, (cfg.get('hooks') or {}).get('post_prepare'), gov_ref, state_dir, 'post_prepare')
    gs_path, gs_sha = load_trusted_script(primary, (cfg.get('checks') or {}).get('gate_script'), gov_ref, state_dir, 'gate_script')
    return pp_path, pp_sha, gs_path, gs_sha


def check_trusted_hooks(primary, cfg, gov_ref):
    """Check and hash trusted hooks without staging them."""
    _, pp = read_trusted_script(primary, (cfg.get('hooks') or {}).get('post_prepare'), gov_ref, 'post_prepare')
    _, gs = read_trusted_script(primary, (cfg.get('checks') or {}).get('gate_script'), gov_ref, 'gate_script')
    return sha256_bytes(pp) if pp is not None else '', sha256_bytes(gs) if gs is not None else ''


def read_gate_cmd_sha(primary, cfg, gov_ref):
    """Return the digest for an informational receipt lookup, if the trusted hooks are readable."""
    if any(not isinstance(cfg.get(key) or {}, dict) for key in ('checks', 'hooks')):
        return None
    with contextlib.redirect_stderr(io.StringIO()):
        try:
            pp_sha, gs_sha = check_trusted_hooks(primary, cfg, gov_ref)
        except (OSError, SystemExit):
            return None
    return compute_gate_cmd_sha(cfg, pp_sha, gs_sha)


def compute_gate_cmd_sha(cfg, post_prepare_sha='', gate_script_sha=''):
    """Hash the sorted JSON command and hook inputs, including a nonblank count regex."""
    checks = cfg.get('checks') or {}
    payload = {
        'gate_cmd': checks.get('gate_cmd'),
        'gate_script': checks.get('gate_script'),
        'gate_script_sha': gate_script_sha or '',
        'gate_success_regex': checks.get('gate_success_regex'),
        'post_prepare_sha': post_prepare_sha or '',
    }
    count_regex = check_regex_value(checks, 'gate_count_regex')
    if count_regex is not None:
        payload['gate_count_regex'] = count_regex
    return sha256_bytes(json.dumps(payload, sort_keys=True).encode('utf-8'))
