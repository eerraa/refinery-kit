#!/usr/bin/env python3
"""Config-only template renderer and safe --update applier for refinery-init.

  render.py --repo PATH --answers JSON_PATH_OR_DASH --dry-run [--update] [--replace FILE ...]
  render.py --repo PATH --answers JSON_PATH_OR_DASH --apply --plan-hash HASH [--update] [--replace FILE ...]
"""
import argparse
import contextlib
import difflib
import json
import os
import re
import shlex
import string
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _repo import fail, file_lock, read_text, resolve_repo_identity, run_git, sha256_text  # noqa: E402

ASSETS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'assets')
PLACEHOLDER_RE = re.compile(r'\b(TODO|TBD|FIXME)\b|<fill-in>', re.I)
HOME_PATH_RE = re.compile(r'(?:(?i:\b[A-Za-z]:[\\/]Users[\\/][^\\/\s]+)|/Users/(?!\*)[^/\s]+|/home/(?!\*)[^/\s]+)')
MAX_PROFILE_LINES = 100
MAX_ENVELOPE_LINES = 40
TOPOLOGY_KEYS = ('mode', 'default_branch', 'integration_branch', 'worktrees_dir', 'worker_slots')
EXCLUDE_BEGIN = '# >>> refinery-kit private >>>'
EXCLUDE_END = '# <<< refinery-kit private <<<'
GITIGNORE_BEGIN = '# >>> refinery-kit >>>'
GITIGNORE_END = '# <<< refinery-kit >>>'


def _load_template(name):
    with open(os.path.join(ASSETS_DIR, name), encoding='utf-8') as f:
        return string.Template(f.read())


def _norm_hook(raw, label):
    if not raw:
        return None
    norm = str(raw).replace('\\', '/')
    while norm.startswith('./'):
        norm = norm[2:]
    if not norm.startswith('.refinery/hooks/') or '..' in norm.split('/'):
        fail(f'{label} must reside inside .refinery/hooks/: {raw!r}')
    return norm


def _optional_regex(answers, existing, key):
    value = answers.get(key, existing.get(key))
    if value is None:
        return None
    if not isinstance(value, str):
        fail(f'checks.{key} must be a regex string or null')
    if not value.strip():
        return None
    try:
        pattern = re.compile(value, re.M)
    except (re.error, OverflowError, RecursionError) as e:
        fail(f'invalid checks.{key} {value!r}: {e}')
    if key == 'gate_count_regex' and pattern.groups > 1:
        fail(f'checks.{key} must have at most one capture group')
    return value


def _validate_command(key, command):
    # This standalone initializer must match refinery's _proc.py command splitting.
    if not isinstance(command, str):
        return
    try:
        argv = shlex.split(command.strip(), posix=(os.name != 'nt'))
    except ValueError:
        return
    if os.name == 'nt':
        argv = [a[1:-1] if len(a) >= 2 and a[0] == a[-1] and a[0] in ('"', "'") else a for a in argv]
    if {'&&', '||', '|', ';', '&', '>', '>>', '<'}.intersection(argv):
        fail(f'checks.{key} contains a shell operator. Commands run without a shell. '
             'Use checks.gate_script for a several-step gate (a .py wrapper also runs on Windows).')


def _normalize_answers(answers, primary, existing_cfg=None):
    ex = existing_cfg or {}
    ex_chk = ex.get('checks') or {}
    ex_hk = ex.get('hooks') or {}

    mode = str(answers.get('mode') or ex.get('mode') or 'team').strip()
    if mode not in ('team', 'private'):
        fail(f'mode must be "team" or "private" (got {mode!r})')
    default_br = str(answers.get('default_branch') or ex.get('default_branch') or 'main').strip()
    integ_br = str(answers.get('integration_branch') or ex.get('integration_branch') or default_br).strip()
    wt_dir = str(answers.get('worktrees_dir') or ex.get('worktrees_dir') or '.refinery/worktrees').strip()

    slots = answers.get('worker_slots') if 'worker_slots' in answers else ex.get('worker_slots', ['w1', 'w2'])
    if not isinstance(slots, list) or not slots:
        fail('worker_slots must be a non-empty list (e.g. ["w1", "w2"])')
    seen_low = {}
    for s in slots:
        if not isinstance(s, str) or not re.match(r'^[A-Za-z0-9_-]+$', s):
            fail(f'invalid slot name {s!r}')
        if s.lower() in seen_low:
            fail(f'duplicate/case-colliding slot name {s!r}')
        seen_low[s.lower()] = s

    fast_value = answers.get('fast_cmd', ex_chk.get('fast_cmd') or None)
    gate_value = answers.get('gate_cmd', ex_chk.get('gate_cmd') or '')
    fast_cmd = str(fast_value).strip() or None if fast_value is not None else None
    gate_cmd = str(gate_value).strip()
    gate_script = _norm_hook(answers.get('gate_script') if 'gate_script' in answers else ex_chk.get('gate_script'), 'gate_script')
    _validate_command('gate_cmd', gate_value)
    _validate_command('fast_cmd', fast_value)
    if not gate_cmd and not gate_script:
        fail('answers must provide non-empty gate_cmd (or gate_script)')
    if not fast_cmd and ex_chk.get('gate_at_submit') is False:
        fail('answers must provide non-empty fast_cmd when checks.gate_at_submit is false')

    pb = answers.get('protected_branches') if 'protected_branches' in answers else ex.get('protected_branches')
    if pb is None:
        pb = [default_br] if integ_br != default_br else []
    if not isinstance(pb, list) or not all(isinstance(x, str) and x.strip() for x in pb):
        fail('protected_branches must be a list of non-empty branch names')

    gate_regex = answers.get('gate_success_regex') if 'gate_success_regex' in answers else ex_chk.get('gate_success_regex')
    if gate_regex is not None:
        gate_regex = str(gate_regex).strip() or None
        if gate_regex:
            try:
                re.compile(gate_regex)
            except re.error as e:
                fail(f'invalid gate_success_regex {gate_regex!r}: {e}')

    heavy_lock = answers.get('heavy_lock') if 'heavy_lock' in answers else ex.get('heavy_lock')
    heavy_lock = str(heavy_lock).strip() or None if heavy_lock is not None else None
    post_prepare = _norm_hook(answers.get('post_prepare') if 'post_prepare' in answers else ex_hk.get('post_prepare'), 'post_prepare')

    gate_count_regex = _optional_regex(answers, ex_chk, 'gate_count_regex')
    if gate_count_regex is None:
        fail('config.json requires checks.gate_count_regex')

    return {
        'repo_name': str(answers.get('repo_name') or os.path.basename(primary.rstrip('/\\')) or 'repo').strip(),
        'mode': mode, 'default_branch': default_br, 'integration_branch': integ_br,
        'protected_branches': list(pb), 'worktrees_dir': wt_dir,
        'worker_slots': list(slots),
        'fast_cmd': fast_cmd, 'gate_cmd': gate_cmd, 'gate_script': gate_script,
        'gate_success_regex': gate_regex,
        'gate_count_regex': gate_count_regex,
        'skip_regex': _optional_regex(answers, ex_chk, 'skip_regex'),
        'gate_timeout_seconds': int(answers.get('gate_timeout_seconds') or ex_chk.get('gate_timeout_seconds') or 900),
        'heavy_lock': heavy_lock,
        'gate_definition_globs': list(answers.get('gate_definition_globs') if 'gate_definition_globs' in answers else ex.get('gate_definition_globs', ['package.json', 'pyproject.toml', 'Makefile'])),
        'post_prepare': post_prepare,
        'extra_never': str(answers.get('extra_never') or '').strip(),
        'guidance_files': list(answers.get('guidance_files') or []),
        'stacks': list(answers.get('stacks') or ['generic']),
    }


def _nested_custom_wt_rel(primary, wt_dir):
    wt_abs = os.path.realpath(wt_dir if os.path.isabs(wt_dir) else os.path.join(primary, wt_dir))
    pri_abs = os.path.realpath(primary)
    try:
        inside = os.path.commonpath([pri_abs, wt_abs]) == pri_abs and wt_abs != pri_abs
    except ValueError:
        inside = False
    if not inside:
        return None
    rel = os.path.relpath(wt_abs, pri_abs).replace('\\', '/')
    if rel == '.refinery/worktrees' or rel.startswith('.refinery/'):
        return None
    return rel


def _stack_checklist(stacks):
    lines = []
    if 'node' in stacks or 'typescript' in stacks:
        lines.append('**JS/TS Hygiene**: Strict type safety, no unpinned dependency drift, and clean worktree/node_modules isolation.')
    if 'python' in stacks:
        lines.append('**Python Hygiene**: Zero resource leaks (`-W error` clean), deterministic imports, and explicit UTF-8 file I/O.')
    if 'rust' in stacks:
        lines.append('**Rust Hygiene**: No unjustified `unsafe`, explicit error handling, and clippy/test parity.')
    if 'go' in stacks:
        lines.append('**Go Hygiene**: Race-detector clean, explicit error returns, and bounded goroutine lifetimes.')
    return '\n'.join(f'{i}. {line}' for i, line in enumerate(lines, 4))


def _render_files(cfg, primary):
    csv_list = lambda items: ', '.join(items) if items else 'none'
    extra = f'- **Repository-specific rule**: {cfg["extra_never"]}' if cfg['extra_never'] else '- **Governance changes**: Diffs touching `.refinery/**` require explicit user approval before promotion.'
    is_sib = cfg['worktrees_dir'].startswith('..') or os.path.isabs(cfg['worktrees_dir'])
    wt_note = 'sibling outside repo — configure harness extra-dir permissions' if is_sib else 'nested inside repo — git-ignored'
    gate_disp = cfg['gate_script'] or cfg['gate_cmd']
    fast_cmd = cfg['fast_cmd']

    subs = {
        'repo_name': cfg['repo_name'], 'mode': cfg['mode'],
        'default_branch': cfg['default_branch'], 'integration_branch': cfg['integration_branch'],
        'worktrees_dir': cfg['worktrees_dir'], 'worktree_placement_note': wt_note,
        'worker_slots_csv': csv_list(cfg['worker_slots']),
        'post_prepare_label': cfg['post_prepare'] or 'none',
        'fast_cmd_label': fast_cmd or 'none', 'gate_cmd': gate_disp,
        'fast_check_step': f' Run the targeted check as often as needed: `{fast_cmd}`.' if fast_cmd else '',
        'gate_timeout_seconds': str(cfg['gate_timeout_seconds']),
        'gate_success_regex_label': cfg['gate_success_regex'] or 'exit-code-0',
        'heavy_lock_label': cfg['heavy_lock'] or 'none',
        'gate_definition_globs_csv': csv_list(cfg['gate_definition_globs']),
        'existing_guidance_label': csv_list(cfg['guidance_files']),
        'extra_never_block': extra,
        'stack_checklist_items': _stack_checklist(cfg['stacks']),
        'repo_name_json': json.dumps(cfg['repo_name']), 'mode_json': json.dumps(cfg['mode']),
        'default_branch_json': json.dumps(cfg['default_branch']),
        'integration_branch_json': json.dumps(cfg['integration_branch']),
        'protected_branches_json': json.dumps(cfg['protected_branches']),
        'worktrees_dir_json': json.dumps(cfg['worktrees_dir']),
        'worker_slots_json': json.dumps(cfg['worker_slots']),
        'fast_cmd_json': json.dumps(fast_cmd),
        'gate_cmd_json': json.dumps(cfg['gate_cmd'] or None),
        'gate_script_json': json.dumps(cfg['gate_script']),
        'gate_success_regex_json': json.dumps(cfg['gate_success_regex']),
        'gate_count_regex_json': json.dumps(cfg['gate_count_regex']),
        'skip_regex_json': json.dumps(cfg['skip_regex']),
        'heavy_lock_json': json.dumps(cfg['heavy_lock']),
        'gate_definition_globs_json': json.dumps(cfg['gate_definition_globs']),
        'post_prepare_json': json.dumps(cfg['post_prepare']),
    }

    rendered = {
        'config.json': _load_template('config.json.tmpl').substitute(subs),
        'profile.md': _load_template('profile.md.tmpl').substitute(subs).rstrip() + '\n',
        'review-checklist.md': _load_template('review-checklist.md.tmpl').substitute(subs).rstrip() + '\n',
        'worker-envelope.md': _load_template('worker-envelope.md.tmpl').substitute(subs).rstrip() + '\n',
    }
    if cfg['mode'] == 'team':
        gi = _load_template('gitignore.tmpl').substitute(subs).rstrip() + '\n'
        wt_abs = os.path.realpath(cfg['worktrees_dir'] if os.path.isabs(cfg['worktrees_dir']) else os.path.join(primary, cfg['worktrees_dir']))
        ref_abs = os.path.realpath(os.path.join(primary, '.refinery'))
        try:
            in_ref = os.path.commonpath([ref_abs, wt_abs]) == ref_abs and wt_abs != ref_abs
        except ValueError:
            in_ref = False
        if in_ref:
            sub_rel = os.path.relpath(wt_abs, ref_abs).replace('\\', '/')
            if sub_rel != 'worktrees' and f'{sub_rel}/' not in gi.splitlines():
                gi += f'{sub_rel}/\n'
        rendered['.gitignore'] = gi
    return rendered


def _iter_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _iter_strings(k)
            yield from _iter_strings(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from _iter_strings(item)


def _validate_rendered(rendered, mode):
    for name, cap in (('profile.md', MAX_PROFILE_LINES), ('worker-envelope.md', MAX_ENVELOPE_LINES)):
        n = len(rendered[name].splitlines())
        if n > cap:
            fail(f'rendered .refinery/{name} has {n} lines (cap <= {cap})')
    for name, txt in rendered.items():
        if PLACEHOLDER_RE.search(txt):
            fail(f'rendered .refinery/{name} contains forbidden placeholder')
        if mode == 'team':
            if name == 'config.json':
                if any(HOME_PATH_RE.search(s) for s in _iter_strings(json.loads(txt))):
                    fail(f'team mode .refinery/{name} contains personal home path')
            elif HOME_PATH_RE.search(txt):
                fail(f'team mode .refinery/{name} contains personal home path')


def _update_marked_block(existing, begin, end, lines):
    block = '\n'.join([begin, *lines, end])
    if begin in existing and end in existing:
        pre = existing.split(begin, 1)[0].rstrip('\n')
        post = existing.split(end, 1)[1].lstrip('\n')
        parts = [p for p in (pre, block, post) if p]
        return '\n'.join(parts) + '\n'
    base = existing.rstrip('\n')
    return (base + '\n' if base else '') + block + '\n'


def _check_active_leases_enforced(state_dir, worker_slots=None):
    q_path = os.path.join(state_dir, 'QUEUE.json')
    if not os.path.isfile(q_path):
        return []
    try:
        q = json.loads(read_text(q_path))
    except ValueError as e:
        fail(f'corrupt {q_path}: {e}')
    if q.get('control_plane') != 'refinery' or type(q.get('schema_version')) is not int or q.get('schema_version') != 1 or not isinstance(q.get('slots'), dict):
        fail(f'refused --update: {q_path} is not a valid Refinery v1 queue')
    slots_list = worker_slots if isinstance(worker_slots, list) and worker_slots else ['w1', 'w2']
    allowed = {s.lower() for s in slots_list if isinstance(s, str)}
    return [
        f"{name}={lease['status']}"
        for name, lease in q['slots'].items()
        if str(name).lower() in allowed and isinstance(lease, dict) and lease.get('status') in ('IN_PROGRESS', 'PINNED')
    ]


def _build_plan(primary, exclude_path, answers, is_update, replace_files):
    ref_dir = os.path.join(primary, '.refinery')
    manifest_path = os.path.join(ref_dir, '.manifest.json')
    cfg_path = os.path.join(ref_dir, 'config.json')
    existing_cfg = json.loads(read_text(cfg_path)) if os.path.isfile(cfg_path) else None
    manifest = json.loads(read_text(manifest_path)) if os.path.isfile(manifest_path) else None

    if not is_update and os.path.exists(cfg_path):
        fail('.refinery/config.json already exists; pass --update to update safely')
    if is_update and not os.path.exists(cfg_path):
        fail('--update requires existing .refinery/config.json')

    cfg = _normalize_answers(answers, primary, existing_cfg if is_update else None)
    if is_update and existing_cfg:
        changed_topo = [k for k in TOPOLOGY_KEYS if existing_cfg.get(k) != cfg.get(k)]
        if changed_topo:
            active = _check_active_leases_enforced(os.path.join(ref_dir, 'state'), existing_cfg.get('worker_slots'))
            if active:
                fail(f'refused topology update ({", ".join(changed_topo)}) while slots have active leases ({", ".join(active)})')

    rendered = _render_files(cfg, primary)

    ops, preserved = [], []
    final_files = dict(rendered)
    replace_set = set(replace_files or [])
    for fname, content in rendered.items():
        fpath = os.path.join(ref_dir, fname)
        if not os.path.exists(fpath):
            ops.append({'path': fpath, 'label': f'.refinery/{fname}', 'action': 'CREATE', 'old': '', 'new': content})
            continue
        cur = read_text(fpath)
        if fname == 'config.json' and is_update and manifest:
            new_obj = json.loads(content)
            cur_obj = json.loads(cur)
            merged = dict(cur_obj)
            for k, v in new_obj.items():
                if isinstance(v, dict) and isinstance(merged.get(k), dict):
                    sub = dict(merged[k])
                    sub.update(v)
                    merged[k] = sub
                else:
                    merged[k] = v
            content = json.dumps(merged, indent=2, ensure_ascii=False) + '\n'
            rendered[fname] = content
            final_files[fname] = content
        if cur == content:
            continue
        if is_update and manifest and fname != 'config.json':
            orig_h = (manifest.get('files') or {}).get(fname)
            if orig_h and sha256_text(cur) != orig_h and fname not in replace_set:
                preserved.append(fname)
                final_files[fname] = cur
                continue
        ops.append({'path': fpath, 'label': f'.refinery/{fname}', 'action': 'UPDATE', 'old': cur, 'new': content})

    # Validate final merged & preserved files AFTER --update merge (catches private->team home paths).
    _validate_rendered(final_files, cfg['mode'])

    # Git ignore hygiene (private -> info/exclude; team custom nested worktrees_dir -> root .gitignore)
    custom_wt = _nested_custom_wt_rel(primary, cfg['worktrees_dir'])
    if cfg['mode'] == 'private':
        lines = ['.refinery/'] + ([f'/{custom_wt}/'] if custom_wt else [])
        old_ex = read_text(exclude_path)
        new_ex = _update_marked_block(old_ex, EXCLUDE_BEGIN, EXCLUDE_END, lines)
        if new_ex != old_ex:
            ops.append({'path': exclude_path, 'label': exclude_path, 'action': 'UPDATE', 'old': old_ex, 'new': new_ex})
    elif custom_wt:
        gi_path = os.path.join(primary, '.gitignore')
        old_gi = read_text(gi_path)
        new_gi = _update_marked_block(old_gi, GITIGNORE_BEGIN, GITIGNORE_END, [f'/{custom_wt}/'])
        if new_gi != old_gi:
            ops.append({'path': gi_path, 'label': '.gitignore', 'action': 'UPDATE' if os.path.exists(gi_path) else 'CREATE', 'old': old_gi, 'new': new_gi})

    manifest_obj = {
        'schema_version': 1, 'mode': cfg['mode'],
        'files': {k: sha256_text(v) for k, v in rendered.items()},
    }
    plan_hash = sha256_text(json.dumps(
        [{'label': o['label'], 'action': o['action'], 'new': o['new']} for o in ops],
        sort_keys=True,
    ))
    return cfg, ops, preserved, manifest_obj, plan_hash


def _apply(primary, ops, manifest_obj):
    ref_dir = os.path.join(primary, '.refinery')
    os.makedirs(ref_dir, exist_ok=True)
    for op in ops:
        os.makedirs(os.path.dirname(os.path.abspath(op['path'])), exist_ok=True)
        tmp = f"{op['path']}.{os.getpid()}.tmp"
        with open(tmp, 'wb') as f:
            f.write(op['new'].encode('utf-8'))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, op['path'])
    mpath = os.path.join(ref_dir, '.manifest.json')
    tmp = f'{mpath}.{os.getpid()}.tmp'
    with open(tmp, 'wb') as f:
        f.write((json.dumps(manifest_obj, indent=2) + '\n').encode('utf-8'))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, mpath)


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding='utf-8', errors='replace')
    p = argparse.ArgumentParser(prog='render.py', description='Config-only template renderer for refinery-init.')
    p.add_argument('--repo', default='.')
    p.add_argument('--primary', default=None)
    p.add_argument('--answers', required=True)
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--apply', action='store_true')
    p.add_argument('--plan-hash', default=None)
    p.add_argument('--update', action='store_true')
    p.add_argument('--replace', action='append', default=[])
    args = p.parse_args(argv)
    if args.dry_run == args.apply:
        fail('specify exactly one of --dry-run or --apply')
    if args.apply and not args.plan_hash:
        fail('--apply requires --plan-hash from --dry-run')

    ident = resolve_repo_identity(args.repo, args.primary)
    if ident.get('bare_requires_primary'):
        fail('bare repository requires --primary <checkout-path>')
    if not ident['is_primary_checkout'] and not args.primary:
        fail(f"run refinery-init from primary checkout, not linked worktree ({ident['primary_checkout']})")
    primary, exclude_path = ident['primary_checkout'], ident['exclude_path']

    raw = sys.stdin.read() if args.answers == '-' else read_text(args.answers, max_bytes=1048576)
    try:
        answers = json.loads(raw)
    except ValueError as e:
        fail(f'invalid answers JSON: {e}')

    state_dir = os.path.join(primary, '.refinery', 'state')
    lock_ctx = file_lock(os.path.join(state_dir, '.cp.lock')) if os.path.isdir(state_dir) else contextlib.nullcontext()
    with lock_ctx:
        cfg, ops, preserved, manifest_obj, plan_hash = _build_plan(primary, exclude_path, answers, args.update, args.replace)
        if args.apply:
            if args.plan_hash.strip() != plan_hash:
                fail(f'plan_hash mismatch (expected {plan_hash}, got {args.plan_hash.strip()}); rerun --dry-run')
            _apply(primary, ops, manifest_obj)

    if args.dry_run:
        print(f'PLAN_HASH={plan_hash}')
        print(f'MODE={cfg["mode"]} PRIMARY={primary}')
        if preserved:
            print(f'PRESERVED_CUSTOMIZED={",".join(preserved)}')
        for op in ops:
            print(f"[{op['action']}] {op['label']}")
            diff = difflib.unified_diff(op['old'].splitlines(True), op['new'].splitlines(True), fromfile=f"a/{op['label']}", tofile=f"b/{op['label']}")
            sys.stdout.write(''.join(diff))
        return 0

    written = [os.path.basename(op['label']) for op in ops]
    print(f"[render] OK mode={cfg['mode']} written={','.join(written) or 'none'} preserved={','.join(preserved) or 'none'}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
