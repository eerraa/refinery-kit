#!/usr/bin/env python3
"""Governance trust-anchor loader, trusted-hook byte snapshotting, and config helpers."""
import json
import os
import re

from _fs import fail, now, sha256_bytes, write_json
from _git import run_git, run_git_bytes
from _review import has_user_decision
from _state import iter_ledger_unlocked

HOST_META_FILENAME = 'host.json'
JOURNAL_FILENAME = '.promote.journal.json'
ALLOWED_HOOK_EXTS = frozenset(('.py', '.ps1', '.sh'))


def state_dir_of(primary):
    return os.path.join(primary, '.refinery', 'state')


def resolve_worktrees_dir(primary, cfg):
    raw = str(cfg.get('worktrees_dir') or '.refinery/worktrees').strip()
    return os.path.realpath(raw if os.path.isabs(raw) else os.path.join(primary, raw))


def configured_slots(cfg):
    workers = list(cfg.get('worker_slots') or ['w1', 'w2'])
    staging = str(cfg.get('staging_slot') or 'staging')
    names = [staging] + [w for w in workers if w != staging]
    seen = {}
    for n in names:
        low = n.lower()
        if low in seen:
            fail(f'case-colliding configured slots {seen[low]!r} and {n!r}')
        seen[low] = n
    return names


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


def load_trusted_script(primary, rel_path, gov_ref, state_dir, label='hook'):
    """Read trusted hook bytes and stage into trusted-hooks/<label>-<sha12><ext>."""
    if not rel_path:
        return None, ''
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


def compute_gate_cmd_sha(cfg, post_prepare_sha='', gate_script_sha=''):
    checks = cfg.get('checks') or {}
    payload = json.dumps({
        'gate_cmd': checks.get('gate_cmd'),
        'gate_script': checks.get('gate_script'),
        'gate_script_sha': gate_script_sha or '',
        'gate_success_regex': checks.get('gate_success_regex'),
        'post_prepare_sha': post_prepare_sha or '',
    }, sort_keys=True).encode('utf-8')
    return sha256_bytes(payload)


def verify_private_trust_anchor(state_dir, gov_ref, cfg_sha, post_prepare_sha, gate_script_sha):
    if gov_ref != 'private-primary':
        return
    hpath = os.path.join(state_dir, HOST_META_FILENAME)
    if not os.path.isfile(hpath):
        fail(f'private mode missing trust anchor {hpath}; run slots.py init --recover-anchor with USER_DECISION')
    with open(hpath, encoding='utf-8') as f:
        meta = json.load(f)
    drifts = []
    if meta.get('config_sha') != cfg_sha:
        drifts.append(('config_sha', cfg_sha))
    if (meta.get('post_prepare_sha') or '') != (post_prepare_sha or ''):
        drifts.append(('post_prepare_sha', post_prepare_sha or f'post_prepare:REMOVED:{cfg_sha[:16]}'))
    if (meta.get('gate_script_sha') or '') != (gate_script_sha or ''):
        drifts.append(('gate_script_sha', gate_script_sha or f'gate_script:REMOVED:{cfg_sha[:16]}'))
    if not drifts:
        return
    rows = iter_ledger_unlocked(state_dir)
    unapproved = [f'{k}={v[:16]}' for k, v in drifts if not has_user_decision(rows, v, action='anchor-drift')]
    if unapproved:
        fail(
            f'refused: private-mode governance/hook drifted from host.json ({", ".join(unapproved)}); '
            f'record USER_DECISION with decision=APPROVE action=anchor-drift naming each new hash and re-run slots.py init'
        )


def verify_anchor_recovery(state_dir, cfg_sha, post_prepare_sha, gate_script_sha, recover_flag):
    required = [('config_sha', cfg_sha)]
    if post_prepare_sha:
        required.append(('post_prepare_sha', post_prepare_sha))
    if gate_script_sha:
        required.append(('gate_script_sha', gate_script_sha))
    rows = iter_ledger_unlocked(state_dir)
    missing = [f'{k}={v[:16]}' for k, v in required if not has_user_decision(rows, v, action='recover-anchor')]
    if not recover_flag or missing:
        fail(
            f'refused init: existing QUEUE.json found without private trust anchor; '
            f'record USER_DECISION with decision=APPROVE action=recover-anchor naming '
            f'{", ".join(missing or [f"config_sha={cfg_sha[:16]}"])} and pass --recover-anchor'
        )


def write_host_anchor(state_dir, cfg_sha, post_prepare_sha, gate_script_sha):
    write_json(os.path.join(state_dir, HOST_META_FILENAME), {
        'schema_version': 1,
        'config_sha': cfg_sha,
        'post_prepare_sha': post_prepare_sha or '',
        'gate_script_sha': gate_script_sha or '',
        'anchored_at': now(),
    })
