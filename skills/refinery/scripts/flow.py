#!/usr/bin/env python3
"""Refinery flow driver: carry changes from a fixed contract to an approved commit and on to the target branch with narrow verbs.

  flow.py [--repo R] [--primary P] plan FILE
  flow.py [--repo R] [--primary P] start CHANGE --slot S --base REF (--model M | --self) [--task-id T]
  flow.py [--repo R] [--primary P] submit CHANGE --sha SHA [--strict]
  flow.py [--repo R] [--primary P] review CHANGE --model M [--task-id T] [--replace] [--fallback REASON]
  flow.py [--repo R] [--primary P] verdict CHANGE --file F [--rule ID=pass:REASON | --rule ID=fail:REASON ...] [--dismiss Fn:REASON ...] [--dry-run]
  flow.py [--repo R] [--primary P] fix CHANGE --slot S (--model M | --self) [--task-id T]
  flow.py [--repo R] [--primary P] handover CHANGE --model M --reason TEXT [--task-id T]
  flow.py [--repo R] [--primary P] stop CHANGE --reason TEXT
  flow.py [--repo R] [--primary P] charter FILE
  flow.py [--repo R] [--primary P] rule TEXT [--change CHANGE]
  flow.py [--repo R] [--primary P] land CHANGE [CHANGE ...] [--target BRANCH] [--dry-run] [--allow-governance-change]
  flow.py [--repo R] [--primary P] cover --model M [--fallback REASON] [CHANGE ...]
  flow.py [--repo R] [--primary P] release [--dry-run]
  flow.py [--repo R] [--primary P] next [CHANGE] [--all] [--direction]
  flow.py [--repo R] [--primary P] report

A change's state is derived only from the ledger rows these verbs append; each carries a `flow` field.

With a `policy` in the trusted config, the diff routes each change at submit. A light-lane change passes the fast
check, lands on the unprotected integration branch before its review (land), is reviewed there (cover, verdict)
and is checked with the rest of the branch before it leaves (release). A strict-lane change keeps the path above.
"""
import argparse
import contextlib
import datetime
import io
import json
import ntpath
import os
from pathlib import Path
import re
import statistics
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import slots  # noqa: E402
from _fs import fail, file_lock, sha256_bytes, warn, write_bytes, write_json  # noqa: E402
from _gate import execute_gate, find_gate_receipt, read_gate_receipt  # noqa: E402
from _git import (  # noqa: E402
    git_diff_changed_lines,
    git_diff_names_no_renames,
    git_diff_status_no_renames,
    glob_match,
    resolve_repo_context,
    run_git,
    run_git_bytes,
)
from _proc import build_command_argv, run_managed_process, sanitize_gate_env  # noqa: E402
from _promote import audit_promotion_commits  # noqa: E402
from _review import (  # noqa: E402
    POS_DECISIONS, active_run_slice, is_full_sha, latest_review_index, resolve_review, role_kind, run_is_cross_family, sha_eq,
    writer_families, writer_models,
)
from _roster import model_family, reviewer_models, roster_path  # noqa: E402
from _state import (  # noqa: E402
    append_event_unlocked,
    iter_ledger_unlocked,
    load_queue_unlocked,
    locked,
)
from _trust import (  # noqa: E402
    JOURNAL_FILENAME,
    compile_check_regex,
    compute_gate_cmd_sha,
    configured_slots,
    gate_at_submit_enabled,
    gate_timeout_seconds,
    lane_of,
    load_trusted_governance,
    load_trusted_hooks,
    policy_of,
    read_gate_cmd_sha,
    resolve_worktrees_dir,
    state_dir_of,
    validate_protected_branches,
)

ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')
MAX_BYTES = 64 * 1024
LIVE = ('PLANNED', 'BUILDING', 'SUBMITTED', 'REVIEWING', 'REWORK', 'FIXING')
# A light-lane change is on the integration branch before its review: LANDED, then CHECKING, then PROMOTED or FLAGGED.
ON_TARGET = ('LANDED', 'CHECKING', 'FLAGGED')
ALLOWED = {None: 'plan', 'PLANNED': 'start', 'BUILDING': 'submit', 'SUBMITTED': 'review', 'REVIEWING': 'verdict',
           'REWORK': 'fix', 'FIXING': 'submit', 'READY': 'land', 'STOPPED': 'next', 'PROMOTED': 'next',
           'LANDED': 'cover', 'CHECKING': 'verdict', 'FLAGGED': 'next'}
# What a refusal also offers when the model of a recorded round cannot run.
OUTAGE = {'BUILDING': 'submit or handover', 'FIXING': 'submit or handover',
          'REVIEWING': 'verdict or review --replace', 'CHECKING': 'verdict or review --replace'}
RAISED = 'raised by the Lead'
RELEASE_KEYS = ('ticket_id', 'task_id', 'dispatch_state', 'reservation_id', 'release_on', 'pinned_at', 'base_sha', 'branch')
CHARTER_MAX = 16 * 1024


def text(v):
    return isinstance(v, str) and bool(v.strip())


def flat(v):
    return ' '.join(str(v).split())


def _unique_keys(pairs):
    if len({k for k, _ in pairs}) != len(pairs):
        raise ValueError('duplicate key')
    return dict(pairs)


def read_json(path, limit=MAX_BYTES):
    """Return (bytes, value) of a UTF-8 JSON file; duplicate keys are refused. limit=None reads a file flow.py wrote itself."""
    try:
        with open(path, 'rb') as f:
            raw = f.read() if limit is None else f.read(limit + 1)
    except OSError as e:
        fail(f'cannot read {path}: {e}')
    if limit is not None and len(raw) > limit:
        fail(f'{path} is larger than 64 KB')
    return raw, decode_json(raw, path)


def decode_json(raw, path):
    try:
        return json.loads(raw.decode('utf-8-sig'), object_pairs_hook=_unique_keys)
    except ValueError as e:
        fail(f'{path} is not UTF-8 JSON: {e}')


def write_brief(sdir, task, lines):
    path = os.path.join(sdir, 'briefs', f'{task}.md')
    write_bytes(path, ('\n'.join(lines) + '\n').encode('utf-8'))
    return path


def check_one_line(statement, label, bad):
    if not text(statement) or statement.splitlines() != [statement]:
        bad(f'{label} must have non-empty one-line text')
    try:
        statement.encode('utf-8')
    except UnicodeEncodeError:
        bad(f'{label} text must encode as UTF-8')


def source_path(primary, source):
    return os.path.abspath(os.path.join(primary, source))


def check_requirements(requirements, criteria, tests, bad):
    if not isinstance(requirements, list) or not requirements:
        bad('requirements must be a non-empty list')
    criterion_ids = {k['id'] for k in criteria}
    ids = set()
    uncited = []
    criterion_texts = '\n'.join(k['text'] for k in criteria)
    for requirement in requirements:
        if not isinstance(requirement, dict) or requirement.keys() != {'id', 'text'}:
            bad('each requirement needs exactly id and text')
        rid, statement = requirement['id'], requirement['text']
        if not isinstance(rid, str) or not ID_RE.fullmatch(rid):
            bad('requirement id must be an id of at most 64 letters, digits, ".", "_" or "-"')
        if re.fullmatch(r'[Ff][0-9]+', rid):
            bad(f'requirement id {rid} is reserved for findings')
        if rid in ids:
            bad(f'requirement ids must be unique: {rid}')
        if rid in criterion_ids:
            bad(f'requirement id {rid} is also a criterion id')
        ids.add(rid)
        check_one_line(statement, f'requirement {rid}', bad)
        citation = rf'(?<![A-Za-z0-9_.-]){re.escape(rid)}(?![A-Za-z0-9_-]|\.[A-Za-z0-9])'
        if not re.search(citation, criterion_texts):
            uncited.append(rid)
    unchecked = [k['id'] for k in criteria if k['by'] == 'check' and not any(t in k['text'] for t in tests)]
    problems = []
    if uncited:
        problems.append(f"uncited requirement ids: {', '.join(uncited)}")
    if unchecked:
        problems.append(f"check criterion ids without a tests text: {', '.join(unchecked)}")
    if problems:
        bad('. '.join(problems))


def check_contract(c, label, primary=None):
    """Validate the contract. Only plan supplies primary to check whether source files exist."""
    def bad(msg):
        fail(f'invalid contract {label}: {msg}')
    keys = {'change', 'criteria', 'goal', 'scope', 'tests'}
    if not isinstance(c, dict) or not keys <= set(c) <= keys | {'invariants', 'requirements', 'sources'}:
        bad('keys must be exactly change, goal, scope, criteria, tests and optionally invariants, requirements and sources')
    if not isinstance(c['change'], str) or not ID_RE.match(c['change']):
        bad('change must be an id of at most 64 letters, digits, ".", "_" or "-"')
    if not text(c['goal']):
        bad('goal must be non-empty text')
    if not isinstance(c['scope'], list) or not c['scope'] or not all(text(g) for g in c['scope']):
        bad('scope must be a non-empty list of non-empty globs')
    if not isinstance(c['tests'], list) or not all(text(t) and '\n' not in t and '\r' not in t for t in c['tests']):
        bad('tests must be a list of non-empty one-line texts')
    # Each invariant is one line of the review brief, so no text may hold a line boundary that str.splitlines knows.
    inv = c.get('invariants', [])
    if not isinstance(inv, list) or not all(text(t) and t.splitlines() == [t] for t in inv):
        bad('invariants must be a list of non-empty one-line texts')
    crit = c['criteria']
    if not isinstance(crit, list) or not crit:
        bad('criteria must be a non-empty list')
    for k in crit:
        if not (isinstance(k, dict) and sorted(k) == ['by', 'id', 'text'] and isinstance(k['id'], str) and ID_RE.match(k['id'])
                and k['by'] in ('check', 'review') and text(k['text'])):
            bad(f'each criterion needs exactly id (an id), by (check or review) and text: {json.dumps(k)[:200]}')
    if len({k['id'] for k in crit}) != len(crit):
        bad('criteria ids must be unique')
    if any(re.fullmatch(r'[Ff][0-9]+', k['id']) for k in crit):
        bad('criterion ids made of F (either case) and digits are reserved for findings')
    if all(k['by'] != 'review' for k in crit):
        bad('at least one criterion must be by review')
    if 'requirements' in c:
        check_requirements(c['requirements'], crit, c['tests'], bad)
    if 'sources' in c:
        sources = c['sources']
        if not isinstance(sources, list) or not sources:
            bad('sources must be a non-empty list')
        for source in sources:
            check_one_line(source, 'each source', bad)
            if primary is not None and not os.path.isfile(os.path.join(primary, source)):
                bad(f'source {source!r} is not an existing file')
    return c


def contract_path(sdir, change):
    return os.path.join(sdir, 'contracts', f'{change}.json')


def revision_path(sdir, digest):
    """Name a revision by the SHA-256 of the exact planned contract bytes."""
    if isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest):
        return os.path.join(sdir, 'contract_revisions', f'{digest}.json')
    return None


def matching_bytes(path, digest):
    if path is None:
        return None
    try:
        with open(path, 'rb') as f:
            raw = f.read()
    except OSError:
        return None
    return raw if sha256_bytes(raw) == digest else None


def stored(sdir, kind, task):
    """One directory per kind of stored file, named by task id, so no two tasks share a path."""
    return os.path.join(sdir, kind, f'{task}.json')


def load_contract(sdir, change, s):
    path = contract_path(sdir, change)
    digest = (s['plan'] or {}).get('contract_sha256')

    def refuse_for_reconcile():
        if matching_bytes(revision_path(sdir, digest), digest) is not None:
            fail(f'refused: {path} is missing or differs from the contract recorded by plan. To restore it, run check.py --reconcile.')

    try:
        with open(path, 'rb') as f:
            raw = f.read()
    except OSError as e:
        if isinstance(e, FileNotFoundError):
            refuse_for_reconcile()
        fail(f'cannot read {path}: {e}')
    matches = sha256_bytes(raw) == digest
    if not matches:
        refuse_for_reconcile()
    c = decode_json(raw, path)
    if not matches:
        fail(f'refused: {path} differs from the contract recorded by plan; plan it again')
    return path, check_contract(c, path)


def allowed(s, every=False):
    """The next verb of a change. A light-lane change lands before its review, unless a review of it has started.

    `every` names all that a refusal may offer: `next` prints one word, and a refusal says every way on.
    """
    if s['state'] == 'SUBMITTED' and s.get('lane') == 'light' and not s['reviews']:
        return 'land or review' if every else 'land'
    if every and s['state'] in ('LANDED', 'FLAGGED'):
        return 'cover or review' if s['state'] == 'LANDED' else 'plan a repair change (flow.py rule "repairs ...")'
    if every and s['state'] in OUTAGE:
        own = s['state'] in ('BUILDING', 'FIXING') and (s['writer'] or {}).get('self') is True
        return ALLOWED[s['state']] if own else OUTAGE[s['state']]
    return ALLOWED[s['state']]


def derive(rows, change):
    """Fold the change's rows written by flow.py into its state; rows without a `flow` field never move it.

    `lane` is the route the latest submit recorded (None without a policy). Land and promote recompute it from the diff.
    """
    s = dict(state=None, since=None, plan=None, first=None, writer=None, review=None, first_review_sha=None, sha=None,
             failed=[], findings=[], found=0, builds=0, reviews=0, own=0, at={}, verdicts=[], stop_reason=None, stop_head=None,
             lane=None, raised=False, judged_sha=None, handovers=0, replaced=0, fallback=None)
    for i, r in enumerate(rows):
        if r.get('ticket') != change or not isinstance(r.get('flow'), str):
            continue
        st, ev, verb, new = s['state'], r.get('event'), r['flow'], None
        if (ev, verb) == ('DECISION', 'plan') and st not in ('READY', 'STOPPED', 'PROMOTED') + ON_TARGET:
            s['plan'], new = r, st or 'PLANNED'
        elif ev == 'DISPATCH' and (verb, st) in (('start', 'PLANNED'), ('fix', 'REWORK')):
            s['writer'], s['first'], s['builds'] = r, s['first'] or r, s['builds'] + 1
            s['own'] += r.get('self') is True  # builds by the Lead itself (--self)
            new = 'BUILDING' if verb == 'start' else 'FIXING'
        elif ((ev, verb) == ('DISPATCH', 'handover') and st in ('BUILDING', 'FIXING')
              and r.get('replaces') == s['writer'].get('task_id')):
            # Another model continues the round in the same slot: same base, branch and round, one more writer.
            s['writer'], s['handovers'] = r, s['handovers'] + 1
        elif ((ev, verb) == ('DISPATCH', 'review') and st in ('REVIEWING', 'CHECKING')
              and r.get('replaces') == s['review'].get('task_id')):
            # A review that ended without a verdict is dispatched again: the same review round, another record.
            s['review'], s['replaced'] = r, s['replaced'] + 1
        elif (ev, verb) == ('RECEIPT', 'submit') and st in ('BUILDING', 'FIXING') and r.get('task_id') == s['writer'].get('task_id'):
            s['sha'], new = r.get('worker_sha'), 'SUBMITTED'
            s['lane'] = r.get('lane') if r.get('lane') in ('light', 'strict') else None
            s['raised'] = s['raised'] or r.get('lane_reason') == RAISED
        elif (ev, verb) == ('DISPATCH', 'review') and st in ('SUBMITTED', 'LANDED'):
            if s['reviews'] == 0:
                s['first_review_sha'] = r.get('review_sha')
            s['review'], s['reviews'], new = r, s['reviews'] + 1, 'REVIEWING' if st == 'SUBMITTED' else 'CHECKING'
        elif (ev, verb) == ('REVIEW', 'verdict') and st in ('REVIEWING', 'CHECKING') and r.get('task_id') == s['review'].get('task_id'):
            s['failed'], s['findings'] = list(r.get('failed') or []), list(r.get('findings') or [])
            s['found'] += len(s['findings']) + len(r.get('dismissed') or [])  # F ids stay unique within the change
            s['verdicts'].append(i)
            s['judged_sha'] = s['review'].get('review_sha')
            s['fallback'] = s['review'].get('fallback') if text(s['review'].get('fallback')) else None
            if st == 'CHECKING':
                # Already on the integration branch: approval completes the change, anything else flags it for a repair change.
                new = 'PROMOTED' if r.get('verdict') == 'APPROVED' else 'FLAGGED'
            elif r.get('verdict') == 'APPROVED':
                new = 'READY'
            elif s['reviews'] == 1 or (s['reviews'] == 2 and r.get('progress') is True):
                # One fix round, and one more when the second review left fewer ids open than the first. The verdict
                # records that itself, so a second review recorded before this rule existed still stops its change.
                new = 'REWORK'
            else:
                new = 'STOPPED'
                s['stop_reason'] = ('second review did not approve' if s['reviews'] == 2
                                    else 'third review did not approve')
        elif (ev, verb) == ('BLOCKED', 'stop') and st in LIVE + ('READY',):
            s['stop_reason'], s['stop_head'] = r.get('reason'), r.get('head')
            new = 'STOPPED'
        elif (ev, verb, st) == ('DECISION', 'land', 'READY') and sha_eq(r.get('approved_sha'), s['sha']):
            new = 'PROMOTED'
        elif ((ev, verb, st) == ('DECISION', 'land', 'SUBMITTED') and r.get('unreviewed') is True
              and sha_eq(r.get('landed_sha'), s['sha'])):
            new = 'LANDED'
        if new and new != st:
            s['state'], s['since'], s['at'][new] = new, r.get('ts'), r.get('ts')
    return s


def expect(rows, change, states):
    s = derive(rows, change)
    if s['state'] not in states:
        fail(f"refused: {change} is {s['state'] or 'UNPLANNED'}; allowed: {allowed(s, every=True)}")
    return s


def recorded_changes(rows):
    # derive always accepts the first plan for a change, even if it ignores a later plan in a terminal state.
    return {r['ticket'] for r in rows if r.get('event') == 'DECISION' and r.get('flow') == 'plan'
            and isinstance(r.get('ticket'), str) and ID_RE.match(r['ticket'])}


def new_task(rows, task):
    # A Windows device name (NUL, NUL.x, ...) would make the files of two tasks the same device.
    if not ID_RE.match(task) or re.fullmatch(r'(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?', task, re.I):
        fail(f'invalid task id {task!r}')
    if any(r.get('event') == 'DISPATCH' and str(r.get('task_id')).lower() == task.lower() for r in rows):
        fail(f'refused: task id {task} is already used; pass another --task-id')
    return task


def consented(rows, digest):
    """Latest-wins owner decision with action=contract-change naming this contract file's sha256."""
    for r in reversed(rows):
        if r.get('event') == 'USER_DECISION' and str(r.get('contract_sha256') or '').strip().lower() == digest:
            if str(r.get('action') or '').strip().lower() == 'contract-change':
                return str(r.get('decision') or '').strip().upper() in POS_DECISIONS
    return False


def trusted_cfg(primary, sdir):
    """Trusted config, with the trusted hooks loaded as prepare and receipt load them."""
    cfg, _, gov_ref = load_trusted_governance(primary)
    load_trusted_hooks(primary, cfg, gov_ref, sdir)
    return cfg


def slot_path(primary, cfg, slot):
    return os.path.realpath(os.path.join(resolve_worktrees_dir(primary, cfg), slot))


def check_plan_case(rows, change, path):
    cdir = os.path.dirname(path)
    files = os.listdir(cdir) if os.path.isdir(cdir) else []
    if (any(n.lower() == f'{change}.json'.lower() and n != f'{change}.json' for n in files)
            or any(n.lower() == change.lower() and n != change for n in recorded_changes(rows))):
        fail(f'refused: a planned change id differs from {change} only in case')


def complete_contract(sdir, change, s, additions):
    if s['plan'] is None:
        fail(f'refused: {change} has no planned contract; run plan with a whole contract first')
    task = (s['first'] or {}).get('task_id')
    sp = stored(sdir, 'start_contract', task) if task else None
    if sp is None or not os.path.isfile(sp):
        fail(f'refused: {change} has no start contract')
    start_ids = {k['id'] for k in read_json(sp, None)[1]['criteria']}
    latest = load_contract(sdir, change, s)[1]
    originals = [k for k in latest['criteria'] if k['id'] in start_ids]
    return dict(latest, criteria=originals + additions['criteria'], tests=additions['tests'])


def cmd_plan(a, primary, sdir):
    """Save the contract bytes in contract_revisions before recording their digest.

    Backfill the preceding revision when the active contract matches its digest.
    Update contracts/<change>.json only after the DECISION append succeeds.
    """
    raw, c = read_json(a.file)
    added_parts = isinstance(c, dict) and c.keys() == {'change', 'criteria', 'tests'}
    if added_parts:
        if not isinstance(c['change'], str) or not ID_RE.fullmatch(c['change']):
            fail(f'invalid contract {a.file}: change must be an id of at most 64 letters, digits, ".", "_" or "-"')
        for key in ('criteria', 'tests'):
            if not isinstance(c[key], list):
                fail(f'invalid contract {a.file}: {key} must be a list')
    else:
        check_contract(c, a.file, primary)
    change = c['change']
    path = contract_path(sdir, change)
    with locked(sdir):
        rows = iter_ledger_unlocked(sdir)
        s = derive(rows, change)
        state = s['state']
        if state in ('READY', 'STOPPED', 'PROMOTED') + ON_TARGET:
            expect(rows, change, LIVE)
        if added_parts:
            check_plan_case(rows, change, path)
            c = complete_contract(sdir, change, s, c)
            raw = json.dumps(c, separators=(',', ':')).encode('utf-8')
            if len(raw) > MAX_BYTES:
                fail(f'contract built from {a.file} is larger than 64 KB')
            check_contract(c, a.file, primary)
        digest = sha256_bytes(raw)
        if state not in (None, 'PLANNED') and not consented(rows, digest) and not writer_completion(sdir, change, s, c):
            fail(f"refused: {change} is {state}; a contract change after start needs the owner's decision: cp.py \"{sdir}\" event "
                 f"USER_DECISION decision=APPROVE action=contract-change contract_sha256={digest} what=\"<the owner's words>\"")
        if not added_parts:
            check_plan_case(rows, change, path)
        load_queue_unlocked(sdir)
        prior_digest = (s['plan'] or {}).get('contract_sha256')
        prior_revision = revision_path(sdir, prior_digest)
        if prior_revision is not None and not os.path.exists(prior_revision):
            prior_raw = matching_bytes(path, prior_digest)
            if prior_raw is not None:
                write_bytes(prior_revision, prior_raw)
        write_bytes(revision_path(sdir, digest), raw)
        append_event_unlocked(sdir, 'DECISION', [('ticket', change), ('what', f'flow plan {change}'), ('flow', 'plan'),
                                                 ('contract_sha256', digest)])
        write_bytes(path, raw)
    print(f"[plan] {change} {state or 'PLANNED'} contract={path} sha256={digest}")
    return 0


def writer_completion(sdir, change, s, c):
    """True when c keeps the latest plan's fixed fields and start's criteria while BUILDING."""
    if s['state'] != 'BUILDING' or not (s['first'] and s['first'].get('task_id')):
        return False
    sp = stored(sdir, 'start_contract', s['first']['task_id'])
    if not os.path.isfile(sp):
        return False
    old = load_contract(sdir, change, s)[1]
    if (c['change'], c['goal'], c['scope'], c.get('invariants', []), c.get('requirements'), c.get('sources')) != (
            old['change'], old['goal'], old['scope'], old.get('invariants', []), old.get('requirements'), old.get('sources')):
        return False
    by_id = {k['id']: k for k in c['criteria']}
    return all(by_id.get(k['id']) == k for k in read_json(sp, None)[1]['criteria'])


def writer_rule_lines(spath, scope):
    """List AGENTS.md, CLAUDE.md and GEMINI.md from the root and scope prefixes.

    Walk existing directories up to the first glob segment with *, ? or [.
    Drive-qualified globs and fixed prefixes containing .. contribute only the root.
    """
    directories = {os.path.normcase(''): ''}
    for glob in scope:
        normalized = glob.replace('\\', '/').lstrip('/')
        if ntpath.splitdrive(normalized)[0]:
            continue
        fixed = []
        for part in normalized.split('/'):
            if any(marker in part for marker in '*?['):
                break
            fixed.append(part)
        if '..' in fixed:
            continue
        prefix = []
        for part in fixed:
            if part in ('', '.'):
                continue
            prefix.append(part)
            rel = os.sep.join(prefix)
            if not os.path.isdir(os.path.join(spath, rel)):
                break
            directories.setdefault(os.path.normcase(rel), rel)

    files = [os.path.join(rel, name)
             for rel in directories.values()
             for name in ('AGENTS.md', 'CLAUDE.md', 'GEMINI.md')
             if os.path.isfile(os.path.join(spath, rel, name))]
    if files:
        yield 'Repository rule files (a nearer file applies to its directory):'
        for rel in sorted(files, key=lambda path: (path.count(os.sep), path)):
            yield f'- {os.path.join(spath, rel)}'


def source_lines(primary, sources, instruction):
    if sources:
        yield f'Read these files for the original statement of the task. The contract in force decides. {instruction}'
        yield from (source_path(primary, source) for source in sources)


def writer_brief(primary, cpath, change, task, spath, lease, extra, scope, gate_at_submit=True,
                 add_criteria=False, start_base=None, sources=(), adaptive=False):
    env = os.path.join(primary, '.refinery', 'worker-envelope.md')
    check = 'the isolated gate' if gate_at_submit else 'checks.fast_cmd'
    if adaptive:
        check = 'checks.fast_cmd or the isolated gate (the trusted policy routes the change)'
    return [f'# Writer brief: change {change}, task {task}',
            f'Contract (read it in full for the complete statement of the change): {cpath}',
            *source_lines(primary, sources,
                          'Report anything the contract leaves out under concerns or answer BLOCKED if it blocks the work.'),
            f'Slot (edit and commit only here): {spath}',
            f"Branch: {lease['branch']}",
            f"Base commit: {lease['base_sha']}",
            *([f'Worker envelope (repository rules): {env}'] if os.path.isfile(env) else []),
            *writer_rule_lines(spath, scope),
            *([f"Start's base commit (for comparisons): {start_base}"] if start_base is not None else []),
            *extra,
            'This brief sets the slot, branch, base commit and answer form. If a repository rule forbids something the contract requires, answer BLOCKED.',
            'Before building, read the contract against the base commit. If a decision, requirement, invariant or',
            'criterion is ambiguous, already broken by the base, or conflicts with another, report it under concerns.',
            'Answer BLOCKED before building when it blocks the work. For an invariant that keeps base behaviour,',
            "run the start's base commit and the change on the same inputs and compare.",
            'Commit on this branch on top of the base commit named above. Change only paths a scope glob matches,',
            'make each tests text occur in a file of the commit, and leave the slot clean.',
            f'The Lead then runs flow.py submit, which runs {check} on the commit.',
            'Return exactly four lines in this form. It takes precedence over any form in an older or customized envelope.',
            'status: READY or BLOCKED',
            'commit: for READY, the full 40-hex SHA of the slot HEAD. For BLOCKED, the full SHA of the last commit made this round or none.',
            'tests: the command and result of the last check you ran. For BLOCKED before any check, give not run.',
            'concerns: every failing check, unmet criterion or mismatch seen, including those judged acceptable, or none. '
            'For BLOCKED, also what blocks you and the last step finished.',
            *([
                'Match each goal decision, requirement and invariant to a test or criterion that would show it.',
                'Add criteria (by check or review) and tests where one is missing. Keep change, goal, scope,',
                'invariants, requirements, sources and the existing criteria exactly. If you add criteria or change tests,',
                'return one JSON object after the four answer lines so the Lead can plan it before submit:',
                f'{{"change": {json.dumps(change)}, "criteria": [every criterion you added], "tests": [the full tests list]}}',
            ] if add_criteria else [])]


def fix_lines(sdir, s, c):
    """Fix brief lines: the last review's failed criteria (evidence, Lead's ruling) and its blocking findings."""
    task = s['review']['task_id']
    answers = {x['id']: x for x in read_json(stored(sdir, 'verdicts', task), None)[1]['answers']}
    rules, found = (read_json(stored(sdir, kind, task), None)[1] for kind in ('rulings', 'findings'))
    texts = {k['id']: k['text'] for k in c['criteria']}
    lines = [f"The base commit is the previous submission {s['sha']}: add commits on top of it.",
             "Fix each failed criterion (with the reviewer's evidence) and each blocking finding:"]
    for i in s['failed']:
        ruling = f" | ruling: {flat(rules[i]['reason'])}" if i in rules else ''
        lines.append(f"- {i}: {flat(texts.get(i, ''))} | evidence: {flat(answers[i]['evidence'])}{ruling}")
    for i in s['findings']:
        lines.append(f"- {i}: {flat(found[i]['location'])} | trigger: {flat(found[i]['trigger'])} | "
                     f"consequence: {flat(found[i]['consequence'])}")
    return lines


def writer_model(a, verb, s, run, run_rows, bind=True):
    """--self: the writer is the Lead of the current run. A --self round (start or fix) binds the run to its change.

    With a policy in the trusted config (bind=False) the Lead writes small changes without ending its session.
    Independence still counts the Lead as a writer of each change it built.
    """
    mode = s['first'].get('self') is True if verb == 'fix' else a.self
    if a.self != mode:
        fail(f"refused: fix uses the mode of {a.change}'s start; pass {'--self' if mode else '--model M'}")
    others = sorted({str(r.get('ticket')) for r in run_rows if r.get('event') == 'DISPATCH' and r.get('flow') in ('start', 'fix')
                     and r.get('ticket') != a.change and (a.self or r.get('self') is True)})
    if bind and others:
        why = 'a --self round binds the run to one change, and it holds a writer round of' if a.self else 'this run is bound by --self to'
        fail(f"refused: {why} {', '.join(others)}; record a new RUN_START in a fresh session to build another change")
    return run.get('lead_model') if a.self else a.model


def keep_stopped_tips(primary, spath, slot, rows):
    if not os.path.isdir(spath):
        return
    head = run_git(spath, 'rev-parse', '--verify', '--quiet', 'HEAD^{commit}', check=False)
    tip = run_git(primary, 'show-ref', '--verify', '--hash', f'refs/heads/slot/{slot}', check=False)
    tips = {result.stdout.strip() for result in (head, tip) if result.returncode == 0}
    for change in sorted(recorded_changes(rows)):
        s = derive(rows, change)
        if s['state'] != 'STOPPED':
            continue
        owned = {sha.strip().lower() for sha in (s['sha'], s['stop_head']) if isinstance(sha, str)}
        for sha in sorted(tips & owned):
            branch = f'stopped/{change}-{sha[:12]}'
            ref = f'refs/heads/{branch}'
            old = run_git(primary, 'show-ref', '--verify', '--hash', ref, check=False)
            if old.returncode == 0:
                if old.stdout.strip() != sha:
                    fail(f'refused: {ref} points to {old.stdout.strip()}, expected {sha}')
            else:
                created = run_git(primary, 'branch', '--', branch, sha, check=False)
                if created.returncode != 0:
                    fail(f"refused: cannot create {ref}: {(created.stderr or created.stdout).strip()}")


def unknown_family_hint(model, path):
    example = json.dumps({'families': {'<family-label>': [model.strip() or '<model-id>']}})
    return (f'Use a non-blank model ID and list it under exactly one family label. '
            f'Create or repair the families table in {path}.\n{example}')


def writer_round(a, primary, sdir, verb):
    """start and fix: reserve the slot as `slots.py prepare --reserve` does, then record the writer DISPATCH and brief."""
    want = 'PLANNED' if verb == 'start' else 'REWORK'
    cfg = trusted_cfg(primary, sdir)
    gate_at_submit = gate_at_submit_enabled(cfg)
    with locked(sdir):
        rows = iter_ledger_unlocked(sdir)
        s = expect(rows, a.change, (want,))
        cpath, c = load_contract(sdir, a.change, s)
        task = new_task(rows, a.task_id or f"{a.change}-w{s['builds'] + 1}")
        run, run_rows = active_run_slice(rows)
        if run is None:
            fail(f'refused: record RUN_START first: cp.py "{sdir}" event RUN_START harness=<host> lead_model=<model>')
        policy = policy_of(cfg)
        model = writer_model(a, verb, s, run, run_rows, bind=policy is None or policy['default_lane'] == 'strict')
        if not text(model):
            fail('refused: --model must be non-empty')
        slot_names = configured_slots(cfg)
        if a.slot not in slot_names:
            fail(f'refused: slot {a.slot!r} is not in configured worker slots {slot_names}')
        if verb == 'start' and a.self and isinstance(run.get('harness'), str) and run_is_cross_family(run):
            lead_family = run.get('lead_family')
            if not isinstance(lead_family, str) or lead_family == 'unknown':
                fail("refused: on a Full host the Lead's recorded family must be known. "
                     "Record a new RUN_START after correcting the roster.\n"
                     f"{unknown_family_hint(model, roster_path())}")
        base, branch, extra = (a.base, None, []) if verb == 'start' else (s['sha'], s['first'].get('branch'), fix_lines(sdir, s, c))
        if verb == 'fix' and a.slot != s['first'].get('slot'):
            fail(f"refused: fix runs in slot {s['first'].get('slot')}, the only slot that may hold the change's branch {branch}")
        if verb == 'start':
            keep_stopped_tips(primary, slot_path(primary, cfg, a.slot), a.slot, rows)
    prep = argparse.Namespace(repo=a.repo, primary=a.primary, slot=a.slot, base=base, ticket=a.change, branch=branch,
                              reserve=True, discard_dirty=False, force_reset_unpromoted=False)
    with contextlib.redirect_stdout(sys.stderr):
        slots.cmd_prepare(prep)
    spath = slot_path(primary, cfg, a.slot)
    with locked(sdir):
        rows = iter_ledger_unlocked(sdir)
        s = expect(rows, a.change, (want,))
        cpath, c = load_contract(sdir, a.change, s)
        new_task(rows, task)
        lease = load_queue_unlocked(sdir)[1]['slots'].get(a.slot) or {}
        if lease.get('status') != 'IN_PROGRESS' or lease.get('ticket_id') != a.change or lease.get('task_id'):
            fail(f'refused: slot {a.slot} is not reserved for {a.change} by prepare')
        if verb == 'start':
            # Keep the start contract in start_contract/<task>.json for writer_completion.
            write_bytes(stored(sdir, 'start_contract', task), read_json(cpath, None)[0])
        brief = None if a.self else write_brief(
            sdir, task,
            writer_brief(primary, cpath, a.change, task, spath, lease, extra, c['scope'],
                         gate_at_submit=gate_at_submit, add_criteria=(verb == 'start'),
                         start_base=s['first']['base_sha'] if verb == 'fix' else None, sources=c.get('sources', ()),
                         adaptive=policy_of(cfg) is not None),
        )
        append_event_unlocked(sdir, 'DISPATCH', [('ticket', a.change), ('task_id', task), ('role', 'implementation'),
                                                 ('model', model.strip()), ('slot', a.slot), ('flow', verb),
                                                 ('base_sha', lease['base_sha']), ('branch', lease['branch']),
                                                 *([('self', True)] if a.self else [])])
    # --self writes no brief: the Lead reads the contract itself (and, in a fix, the lines a fix brief would hold).
    if a.self:
        paths = (source_path(primary, source) for source in c.get('sources', ()))
        print(task, cpath, spath, *extra, *paths, sep='\n')
    else:
        print(task, brief, spath, sep='\n')
    return 0


def cmd_start(a, primary, sdir):
    return writer_round(a, primary, sdir, 'start')


def cmd_handover(a, primary, sdir):
    """Another model continues a writer round whose writer ended without an answer.

    The slot, branch, base and round stay. Both models count as writers of the change, so a cross-family review must be
    independent of both (or be recorded as a fallback).
    """
    if not text(a.model) or not text(a.reason):
        fail('refused: --model and --reason must be non-empty')
    cfg = trusted_cfg(primary, sdir)
    with locked(sdir):
        rows = iter_ledger_unlocked(sdir)
        s = expect(rows, a.change, ('BUILDING', 'FIXING'))
        old = s['writer']
        if old.get('self') is True or s['first'].get('self') is True:
            fail(f'refused: the Lead builds {a.change} itself (--self); there is no writer to hand over from')
        if a.model.strip() == str(old.get('model') or '').strip():
            fail(f"refused: {a.model.strip()} is the recorded writer; retry it under the same record instead "
                 '(references/escalation.md, restart)')
        cpath, c = load_contract(sdir, a.change, s)
        task = new_task(rows, a.task_id or f"{a.change}-w{s['builds']}.{s['handovers'] + 2}")
        if active_run_slice(rows)[0] is None:
            fail(f'refused: record RUN_START first: cp.py "{sdir}" event RUN_START harness=<host> lead_model=<model>')
        slot = s['first'].get('slot')
        spath = slot_path(primary, cfg, slot)
        lease = load_queue_unlocked(sdir)[1]['slots'].get(slot) or {}
        if (lease.get('status') != 'IN_PROGRESS' or lease.get('ticket_id') != a.change
                or lease.get('task_id') != old.get('task_id')):
            fail(f"refused: slot {slot} is not held by {a.change}'s writer task {old.get('task_id')}")
        head = run_git(spath, 'rev-parse', '--verify', '--quiet', 'HEAD^{commit}', check=False).stdout.strip()
        count = run_git(spath, 'rev-list', '--count', f"{lease['base_sha']}..HEAD", check=False).stdout.strip() or '?'
        dirty = bool(run_git(spath, 'status', '--porcelain', check=False).stdout.strip())
        fixing = s['state'] == 'FIXING'
        extra = [f"You take this round over from {flat(old.get('model'))}, which ended without an answer. "
                 f"The slot holds {count} commit(s) of this round on top of the base commit; its HEAD is {head or 'unknown'}."
                 + (' It also holds uncommitted files of that writer: keep what serves the contract and remove the rest.'
                    if dirty else ''),
                 'You answer for the whole change. Read those commits against the contract, keep what is right, and correct '
                 'or finish the rest with new commits on top. Do not rewrite or drop existing commits.',
                 'Where the worker envelope has you confirm that HEAD equals the base commit, confirm instead that HEAD is the '
                 'commit named above and that the base commit is its ancestor.',
                 *(fix_lines(sdir, s, c) if fixing else [])]
        brief = write_brief(
            sdir, task,
            writer_brief(primary, cpath, a.change, task, spath, lease, extra, c['scope'],
                         gate_at_submit=gate_at_submit_enabled(cfg), add_criteria=not fixing,
                         start_base=s['first']['base_sha'] if fixing else None, sources=c.get('sources', ()),
                         adaptive=policy_of(cfg) is not None))
        append_event_unlocked(sdir, 'DISPATCH', [('ticket', a.change), ('task_id', task), ('role', 'implementation'),
                                                 ('model', a.model.strip()), ('slot', slot), ('flow', 'handover'),
                                                 ('base_sha', lease['base_sha']), ('branch', lease['branch']),
                                                 ('replaces', old.get('task_id')), ('reason', flat(a.reason))])
    print(task, brief, spath, sep='\n')
    return 0


def cmd_fix(a, primary, sdir):
    return writer_round(a, primary, sdir, 'fix')


def receipt_fails(rargs, record, tracked_only=False):
    """Apply every check of `slots.py receipt` for the slot and task; return its FAIL lines (none when all pass)."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = slots.cmd_receipt(rargs, record=record, tracked_only=tracked_only)
    return [] if rc == 0 else [ln for ln in buf.getvalue().splitlines() if ln.startswith('FAIL ')] or ['FAIL receipt: refused']


def fast_check(cfg, sdir, primary, spath, sha, base, task):
    """Run the trusted checks.fast_cmd in the slot with the gate's environment, timeout and heavy lock; return (log, problem)."""
    checks = cfg.get('checks') or {}
    cmd, heavy, timeout = checks.get('fast_cmd'), cfg.get('heavy_lock'), gate_timeout_seconds(checks)
    if not cmd:
        return None, 'the trusted config has no checks.fast_cmd'
    env = sanitize_gate_env(os.environ, {'REFINERY_CANDIDATE_SHA': sha, 'REFINERY_BASE_SHA': base,
                                          'REFINERY_WORKTREE': spath, 'REFINERY_PRIMARY': primary})
    lock = file_lock(os.path.join(sdir, f'.lock.{heavy}'), timeout=max(timeout, 1800)) if heavy else contextlib.nullcontext()
    t0 = time.monotonic()
    try:
        with lock:
            rc, out, errs, timed_out = run_managed_process(build_command_argv(cmd, env=env), cwd=spath, timeout=timeout, env=env)
    except OSError as e:
        rc, out, errs, timed_out = 127, '', f'launch failed: {e}', False
    log = os.path.join(sdir, 'logs', f'{task}.log')
    write_bytes(log, f'$ {cmd}\nexit={rc} timed_out={timed_out} seconds={time.monotonic() - t0:.1f}\n{out}\n{errs}\n'.encode('utf-8'))
    dirty = [ln for ln in run_git(spath, 'status', '--porcelain', '--untracked-files=no').stdout.splitlines() if ln.strip()]
    head = run_git(spath, 'rev-parse', 'HEAD').stdout.strip().lower()
    problems = ([f'exit {rc}'] if rc else []) + (['timed out'] if timed_out else [])
    problems += ([f'changed {len(dirty)} tracked file(s)'] if dirty else []) + ([f'moved HEAD to {head[:12]}'] if head != sha else [])
    return log, '; '.join(problems)


def cmd_submit(a, primary, sdir):
    with locked(sdir):
        s = expect(iter_ledger_unlocked(sdir), a.change, ('BUILDING', 'FIXING'))
        c = load_contract(sdir, a.change, s)[1]
    plan_sha = (s['plan'] or {}).get('contract_sha256')
    cfg = trusted_cfg(primary, sdir)
    adaptive = policy_of(cfg) is not None
    # Without a policy every change is strict, and gate_at_submit alone chooses between the gate and the fast check.
    full_gate, lane, why = gate_at_submit_enabled(cfg), 'strict', ''
    task, slot, base, sha = s['writer']['task_id'], s['writer']['slot'], s['first']['base_sha'], a.sha.strip().lower()
    rargs = argparse.Namespace(repo=a.repo, primary=a.primary, slot=slot, task_id=task, worker_sha=a.sha)
    fails, log, err, gate_res = receipt_fails(rargs, lambda *_: 0), None, '', None
    if not fails:
        out = [p for p in git_diff_names_no_renames(primary, base, sha) if not any(glob_match(p, g) for g in c['scope'])]
        if out:
            fails.append(f"FAIL scope: {len(out)} changed path(s) match no scope glob: {', '.join(out[:10])}")
        miss = [t for t in c['tests'] if run_git(primary, 'grep', '-q', '-F', '-e', t, sha, '--', check=False).returncode != 0]
        if miss:
            fails.append(f"FAIL tests: not found in any file of {sha[:12]}: {'; '.join(miss)}")
    if not fails:
        # The diff from start's base routes the change. A lane the Lead raised stays raised in later rounds.
        lane, why = lane_of(primary, cfg, base, sha, forced=getattr(a, 'strict', False) or s['raised'])
        if lane == 'light' and s['lane'] == 'strict':
            lane, why = 'strict', 'an earlier round of this change was strict'
        full_gate = full_gate and lane != 'light'
        if full_gate:
            gate_res = execute_gate(a.repo, a.primary, sha, base, ticket=a.change)
            if not gate_res['passed']:
                fails.append(f"FAIL gate: {'; '.join(gate_res['reasons'])}")
        else:
            log, err = fast_check(cfg, sdir, primary, slot_path(primary, cfg, slot), sha, base, task)
            if err:
                hint = '; the light lane needs checks.fast_cmd (or submit --strict)' if lane == 'light' and log is None else ''
                fails.append(f'FAIL fast_cmd: {err}{hint}')
    if not fails:
        extra = [('gate', gate_res['result_path'])] if full_gate else [('log', log)]
        if adaptive:
            extra += [('lane', lane), ('lane_reason', why)]

        def record(rows, tid, base_sha, wsha):
            # Inside the receipt checks' hold of the state lock: the change must still wait for this writer task.
            cur = expect(rows, a.change, ('BUILDING', 'FIXING'))
            if cur['writer']['task_id'] != task:
                fail(f'refused: {a.change} no longer waits for {task}')
            now_sha = (cur['plan'] or {}).get('contract_sha256')
            if now_sha != plan_sha and not (isinstance(now_sha, str) and consented(rows, now_sha.strip().lower())):
                fail(f'refused: the contract of {a.change} changed while submit ran; run flow.py submit again')
            append_event_unlocked(sdir, 'RECEIPT', [('ticket', tid), ('task_id', task), ('status', 'READY'), ('worker_sha', wsha),
                                                    ('base_sha', base_sha), ('flow', 'submit'), *extra])
            return 0
        # For fast_cmd, the full checks passed before it ran so untracked files it leaves in the slot are allowed.
        fails = receipt_fails(rargs, record, tracked_only=not full_gate)
    if fails:
        print(*fails, sep='\n')
        if gate_res is not None and not gate_res['passed']:
            if gate_res['log_path']:
                print(f"log: {gate_res['log_path']}")
            print(f"gate: {gate_res['result_path']}", *gate_res['record'].get('output_tail', []), sep='\n')
        elif err and log:
            with open(log, encoding='utf-8', errors='replace') as f:
                print(f'log: {log}', *f.read().splitlines()[-20:], sep='\n')
        return 1
    route = f' lane={lane}' if adaptive else ''
    if full_gate:
        print(f"[submit] {a.change} SUBMITTED {sha} gate={gate_res['result_path']}{route}")
    else:
        print(f'[submit] {a.change} SUBMITTED {sha} log={log}{route}')
    return 0


DEFAULT_SKIP_REGEX = re.compile(r'skip|xfail|expectedfailure|^\s*#\s*if\s+0\b|\bDISABLED_|\b(?:DISABLED|WILL_FAIL)\b', re.I)


def is_test_file(path):
    *dirs, name = path.split('/')
    stem, _, ext = name.rpartition('.')
    return ('test' in dirs or 'tests' in dirs or name.startswith('test')
            or bool(ext and stem.endswith(('_test', '.test', '.spec'))))


def review_test_change_lines(primary, base, sha, cfg):
    removed_files, definitions, skip_markers = [], [], []
    globs = cfg.get('gate_definition_globs')
    globs = [pattern for pattern in globs if isinstance(pattern, str)] if isinstance(globs, list) else []
    checks = cfg.get('checks')
    try:
        skip_regex = compile_check_regex(checks, 'skip_regex') if isinstance(checks, dict) else None
    except ValueError:
        yield 'Invalid checks.skip_regex. Using default skip and disable markers.'
        skip_regex = None
    skip_regex = skip_regex or DEFAULT_SKIP_REGEX
    incomplete = False
    try:
        for status, path in git_diff_status_no_renames(primary, base, sha):
            test_file = is_test_file(path)
            definition = any(glob_match(path, pattern) for pattern in globs)
            display_path = path if path.isprintable() else repr(path)
            if test_file and status == 'D':
                removed_files.append(display_path)
            if definition:
                definitions.append(display_path)
            if status != 'D' and (test_file or definition):
                for sign, line in git_diff_changed_lines(primary, base, sha, path):
                    if sign == '+' and skip_regex.search(line):
                        skip_markers.append(f'{display_path}: {line.strip()}')
    except OSError:
        incomplete = True

    for heading, entries in (
        ('Removed test files', removed_files),
        ('Changed test and build definitions', definitions),
        ('New skip or disable markers', skip_markers),
    ):
        if entries:
            yield f'{heading}:'
            yield from (f'- {entry}' for entry in entries[:50])
            if len(entries) > 50:
                yield f'and {len(entries) - 50} more'
        else:
            yield f'{heading}: none'
    if incomplete:
        yield 'Test change lists may be incomplete (git diff failed).'
    yield 'These lists compare the original base with the reviewed commit.'
    yield 'The diff treats a renamed file as a removal and an addition.'
    yield 'Weigh this evidence when answering, and never change an answer on this evidence alone.'


def review_gate_evidence(primary, sdir, base, sha):
    with contextlib.redirect_stderr(io.StringIO()):
        try:
            cfg, cfg_sha, gov_ref = load_trusted_governance(primary)
        except (AttributeError, OSError, SystemExit):
            cfg, cfg_sha, gov_ref = {}, None, None
    cmd_sha = read_gate_cmd_sha(primary, cfg, gov_ref) if cfg_sha is not None else None
    for label, commit in (('Reviewed tree', sha), ('Base tree', base)):
        receipt = find_gate_receipt(primary, sdir, commit, cfg_sha, cmd_sha)
        count = receipt.get('test_count') if receipt is not None else None
        yield f'{label} test count: {count if type(count) is int else "unknown"}'
    yield from review_test_change_lines(primary, base, sha, cfg)


def review_brief(primary, sdir, cpath, change, task, sha, base, prev, asked, fpath, invariants,
                 requirements=(), sources=(), *, verdict_path=None, landed=False):
    checklist = os.path.join(primary, '.refinery', 'review-checklist.md')
    return [f'# Review brief: change {change}, task {task}',
            f'Contract (goal, scope, criteria): {cpath}',
            *source_lines(primary, sources, 'Answer only the listed ids and put anything the contract leaves out in notes.'),
            *([f'Review checklist: {checklist}'] if os.path.isfile(checklist) else []),
            f'Repository: {primary}',
            f'Commit to review: {sha}',
            f'Base: {base}',
            *(['This change is already on the integration branch: it landed before review. Judge it as any other change. '
               'A verdict that is not approved flags it for a repair change.'] if landed else []),
            *([f'The previous review read {prev} and failed it. Read the difference between the two commits. '
               'Answer a carried criterion id for the whole criterion in the contract in force. If that id is absent, answer pass '
               'and cite its removal. A carried F id passes when its recorded defect no longer exists in the reviewed commit, '
               'wherever it was fixed.'] if prev else []),
            f"Ids to answer: {', '.join(asked)}",
            *([f'F ids are blocking findings of earlier reviews; pass means closed: {fpath}'] if fpath else []),
            'Read only: do not edit, create or delete files in the repository or any of its worktrees. '
            "Do not commit, switch branches or start other agents. Delete any file this task created in the host's temporary location.",
            *([f'Verdict file: {verdict_path}',
               'If the host lets you write there, put only the verdict JSON below in that file and leave it in place '
               'as the exception to temporary file cleanup. Then answer with one line saying the verdict is in the file.',
               'Only if you cannot write there, follow the instruction below to return the verdict JSON as your answer.']
              if verdict_path is not None else []),
            f'Read the change with: git -C "{primary}" diff {prev or base} {sha}',
            *review_gate_evidence(primary, sdir, base, sha),
            'Answer each listed id exactly once, judging each on its own. Unlisted ids are refused.',
            'Answer fail only for a demonstrated violation of what the id asks. Show a criterion the reviewed commit breaks '
            'or, on a later review, a carried criterion still broken or a carried finding still open.',
            'For fail, name the clause by kind and id (criterion R2, requirement Q1, invariant I2), the trigger (input or steps), '
            "and the expected and observed outcomes. For a regression, also give the base commit's outcome. "
            'That evidence suffices. Give a source location (file:line) when there is one.',
            'Answer uncertain when the stated cases hold but the contract leaves a relevant case undecided '
            '(such as an input, limit or format). Naming that case suffices as evidence. The Lead rules on each uncertain. '
            'Otherwise answer pass.',
            'Findings: report a defect outside the listed ids only when, on the default configuration of git and the tools,',
            "with the Lead's input and the repository's trusted config and hooks behaving, the reviewed commits bring in",
            'a wrong outcome that the base commit does not already give and that breaks a criterion of the contract or one',
            'of its invariants (location, trigger, consequence). Each finding blocks unless the Lead dismisses it. A defect',
            'the base commit already has is a note, which the Lead may plan as a new change; unusual local configuration,',
            'misbehaving trusted parts, more tests, wording and style are also notes: notes never change the verdict.',
            *(['Requirements of this contract:', *(f"- {r['id']}: {r['text']}" for r in requirements)] if requirements else []),
            *(['Invariants of this contract:', *(f'- I{i}: {t}' for i, t in enumerate(invariants, 1))] if invariants
              else ['Invariants of this contract: none stated.']),
            'Return only this JSON object (UTF-8, at most 64 KB; findings may be empty):',
            f'{{"review_sha": "{sha}", "answers": [{{"id": "<listed id>", "answer": "pass|fail|uncertain",',
            '  "evidence": "<text>"}], "findings": [{"location": "<file:line>", "trigger": "<input or steps>",',
            '  "consequence": "<what goes wrong>"}], "notes": ["<text>"]}']


def verdict_file(primary, task):
    """Where the reviewer of this task is asked to leave its verdict: outside the checkout, one file per task."""
    key = sha256_bytes(os.fsencode(primary))[:16]
    return str(Path(tempfile.gettempdir()) / 'refinery-verdicts' / key / f'{task}.json')


def prepare_verdict_path(primary, task):
    worktrees = run_git_bytes(primary, 'worktree', 'list', '--porcelain', '-z', check=False)
    if worktrees.returncode:
        raise OSError(f'cannot list worktrees: {os.fsdecode(worktrees.stderr).strip()}')
    roots = {Path(primary)}
    roots.update(Path(os.fsdecode(field.removeprefix(b'worktree '))).resolve()
                 for field in worktrees.stdout.split(b'\0') if field.startswith(b'worktree '))

    path = Path(verdict_file(primary, task))
    folder, temp = path.parent, Path(tempfile.gettempdir())
    verdict_path = str(path)
    if verdict_path.splitlines() != [verdict_path]:
        raise ValueError('verdict path contains a line break')
    try:
        verdict_path.encode('utf-8')
    except UnicodeEncodeError as e:
        raise ValueError(f'verdict path cannot be written in the UTF-8 brief: {e}') from e
    try:
        verdict_path.encode(getattr(sys.stdout, 'encoding', None) or 'utf-8')
    except UnicodeEncodeError as e:
        raise ValueError(f'verdict path cannot be written to stdout: {e}') from e

    ancestors = {parent for route in (folder, temp.resolve(), folder.resolve()) for parent in (route, *route.parents)}
    for root in roots:
        # File identity also detects spelling differences on case-insensitive POSIX volumes.
        if root in ancestors or (root.exists() and any(p.exists() and p.samefile(root) for p in ancestors)):
            raise ValueError(f'verdict directory must be outside the repository and its worktrees: {folder} '
                             '(check TMPDIR, TEMP or TMP)')

    folder.mkdir(parents=True, exist_ok=True)
    # An existing folder may allow lookup but deny file creation.
    with tempfile.TemporaryFile(dir=folder):
        pass
    path.unlink(missing_ok=True)
    return verdict_path


def dispatch_review(change, model, task_id, primary, sdir, replace=False, fallback=None):
    """Record one review DISPATCH and write its brief; return (task, brief path, verdict path or None).

    `replace` dispatches again a review that ended without a verdict, to any eligible model. `fallback` (a reason)
    admits a reviewer of a writer's family in a cross-family run when no other family can run: the review is recorded
    as not family-independent and a later promotion accepts it as such.
    """
    a = argparse.Namespace(change=change, model=model, task_id=task_id)
    if fallback is not None and not text(fallback):
        fail('refused: --fallback needs the reason no reviewer of another family can run')
    with locked(sdir):
        rows = iter_ledger_unlocked(sdir)
        s = expect(rows, a.change, ('REVIEWING', 'CHECKING') if replace else ('SUBMITTED', 'LANDED'))
        cpath, c = load_contract(sdir, a.change, s)
        if replace and text(a.model) and a.model.strip() == str(s['review'].get('model') or '').strip():
            fail(f"refused: {a.model.strip()} holds the recorded review; retry it under the same record instead "
                 '(references/escalation.md, restart)')
        if replace:
            taken = {str(r.get('task_id')).lower() for r in rows if r.get('event') == 'DISPATCH'}
            stem = f"{a.change}-r{s['reviews']}"
            default = next(f'{stem}.{n}' for n in range(2, len(taken) + 3) if f'{stem}.{n}'.lower() not in taken)
        else:
            default = f"{a.change}-r{s['reviews'] + 1}"
        task = new_task(rows, a.task_id or default)
        run, _ = active_run_slice(rows)
        cross_family = run_is_cross_family(run)
        fam = None
        if cross_family:
            path = roster_path()
            fam = model_family(a.model, path)
            writers = writer_families(rows, a.change)
            if fallback is None and (fam == 'unknown' or fam in writers):
                message = (f"refused: on a Full host the reviewer's family ({fam}) must be known and differ from every writer's "
                           f"({', '.join(sorted(writers))}). If no reviewer of another family can run, "
                           'pass --fallback "<reason>" (references/outage.md)')
                if fam == 'unknown':
                    message += f"\n{unknown_family_hint(a.model, path)}"
                fail(message)
            if fallback is not None and fam == 'unknown':
                fail("refused: --fallback admits a reviewer of a writer's family, and this reviewer's family is unknown\n"
                     f'{unknown_family_hint(a.model, path)}')
            if fallback is not None and fam not in writers:
                fail(f"refused: {a.model.strip()} ({fam}) is independent of every writer; dispatch it without --fallback")
        elif fallback is not None:
            fail('refused: --fallback applies to a cross-family run; this run already reviews within one family')
        asked = s['failed'] + s['findings'] if s['verdicts'] else [k['id'] for k in c['criteria'] if k['by'] == 'review']
        if not text(a.model) or not asked:
            fail('refused: --model must be non-empty and the review must have criteria to ask')
        harness = ((run or {}).get('harness') or '').strip()
        if (not cross_family or fallback is not None) and harness:
            path = roster_path()
            reviewers = reviewer_models(harness, path)
            writers = set(writer_models(rows, a.change))
            if a.model.strip() in writers:
                # Under a fallback only the reviewer's own family is known to run.
                alternate = next((model for model in reviewers if model not in writers
                                  and (fallback is None or model_family(model, path) == fam)), None)
                if alternate is not None:
                    fail(f"refused: --model matches a writer's model; use reviewer {alternate!r} from the roster at {path}")
        prev = s['judged_sha']
        # Carried F ids come from every earlier verdict of the change.
        fpath = ', '.join(stored(sdir, 'findings', rows[i]['task_id']) for i in s['verdicts']
                          if any(x.startswith('F') for x in asked)) or None
        brief_args = (primary, sdir, cpath, a.change, task, s['sha'], s['first']['base_sha'], prev, asked,
                      fpath, c.get('invariants', []), c.get('requirements', []), c.get('sources', ()))
        landed = s['state'] in ('LANDED', 'CHECKING')
        try:
            verdict_path = prepare_verdict_path(primary, task)
            brief = write_brief(sdir, task, review_brief(*brief_args, verdict_path=verdict_path, landed=landed))
        except Exception as e:
            verdict_path = None
            reason = str(e) or type(e).__name__
            if not reason.isprintable():
                reason = json.dumps(reason)
            encoding = getattr(sys.stderr, 'encoding', None) or 'utf-8'
            reason = reason.encode(encoding, 'backslashreplace').decode(encoding)
            warn(f'no verdict file is offered for this review: {reason}')
            brief = write_brief(sdir, task, review_brief(*brief_args, landed=landed))
        append_event_unlocked(sdir, 'DISPATCH', [('ticket', a.change), ('task_id', task), ('role', 'review'), ('model', a.model.strip()),
                                                 ('slot', f"{s['first']['slot']}-readonly"), ('review_sha', s['sha']),
                                                 ('read_only', True), ('flow', 'review'), ('asked', asked),
                                                 *([('replaces', s['review']['task_id'])] if replace else []),
                                                 *([('fallback', flat(fallback))] if fallback is not None else [])],
                              dispatch_family=fam)
    return task, brief, verdict_path


def cmd_review(a, primary, sdir):
    task, brief, verdict_path = dispatch_review(a.change, a.model, a.task_id, primary, sdir,
                                                replace=getattr(a, 'replace', False), fallback=getattr(a, 'fallback', None))
    print(task, brief, sep='\n')
    if verdict_path is not None:
        print(verdict_path)
    return 0


def repaired(rows, change):
    """True when a PROMOTED change names this one in a `repairs <change>:` ruling."""
    prefix = f'repairs {change}:'
    for row in rows:
        follow, ruling = row.get('ticket'), row.get('ruling')
        if ((row.get('event'), row.get('flow')) == ('DECISION', 'rule') and text(follow) and follow != change
                and isinstance(ruling, str) and ruling.startswith(prefix) and derive(rows, follow)['state'] == 'PROMOTED'):
            return True
    return False


def unreviewed_changes(rows):
    """Changes on the integration branch that no review has approved and no PROMOTED change repairs."""
    out = []
    for change in sorted(recorded_changes(rows)):
        state = derive(rows, change)['state']
        if state in ('LANDED', 'CHECKING') or (state == 'FLAGGED' and not repaired(rows, change)):
            out.append(change)
    return out


def cmd_cover(a, primary, sdir):
    """Review changes that landed before review: a review record and brief per change, and one batch brief so that a
    single fresh reviewer reads them all. Each verdict is recorded with `flow.py verdict CHANGE --file F`."""
    if not text(a.model):
        fail('refused: --model must be non-empty')
    rows = iter_ledger_unlocked(sdir)
    named = list(dict.fromkeys(a.changes))
    names = named or [c for c in sorted(recorded_changes(rows)) if derive(rows, c)['state'] == 'LANDED']
    if not names:
        fail('refused: no change is LANDED and waiting for review')
    done, skipped = [], []
    for change in names:
        if derive(rows, change)['state'] != 'LANDED':
            skipped.append((change, f"is {derive(rows, change)['state'] or 'UNPLANNED'}, not LANDED"))
            continue
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                done.append((change, *dispatch_review(change, a.model, None, primary, sdir, fallback=getattr(a, 'fallback', None))))
            sys.stderr.write(err.getvalue())
        except SystemExit:
            skipped.append((change, flat(err.getvalue())))
    for change, reason in skipped:
        print(f'skipped {change}: {reason}', file=sys.stderr)
    if not done:
        fail('refused: no named or LANDED change can be reviewed by this model')
    with locked(sdir):
        count = sum(1 for r in iter_ledger_unlocked(sdir) if (r.get('event'), r.get('flow')) == ('DECISION', 'cover'))
        batch = f'cover-batch-{count + 1}'
        brief = write_brief(sdir, batch, [
            f'# Review batch {batch}: {len(done)} change(s) already on the integration branch',
            'Each change below landed before review. Review them one at a time, each by its own brief.',
            'Each brief names its contract, commit, base, the ids to answer and where its verdict goes.',
            'Give one verdict per change. A defect in one change never changes the answers of another.',
            *(f'- {change}: {path}' + (f' | verdict file: {verdict_path}' if verdict_path else '')
              for change, _, path, verdict_path in done),
            'When all are done, answer with one line per change: its id, then either that its verdict file is written '
            "or its verdict JSON. This answer form replaces the one in each change's brief."])
        append_event_unlocked(sdir, 'DECISION', [('what', f'flow cover {batch}'), ('flow', 'cover'), ('batch', batch),
                                                 ('model', a.model.strip()), ('changes', [d[0] for d in done])])
    print(batch, brief, sep='\n')
    for change, task, path, verdict_path in done:
        print(change, task, path, verdict_path or '-')
    return 1 if named and skipped else 0


def parse_rules(items):
    rules = {}
    for item in items:
        m = re.fullmatch(r'([^=]+)=(pass|fail):(.*\S.*)', item, re.S)
        if not m or m.group(1) in rules:
            fail(f'--rule {item!r} must be ID=pass:REASON or ID=fail:REASON, once per id')
        rules[m.group(1)] = (m.group(2), m.group(3).strip())
    return rules


def parse_dismiss(items, ids):
    out = {}
    for item in items:
        m = re.fullmatch(r'(F[1-9][0-9]*):(.*\S.*)', item, re.S)
        if not m or m.group(1) in out:
            fail(f'--dismiss {item!r} must be Fn:REASON with a non-empty reason, once per finding')
        if m.group(1) not in ids:
            fail(f"--dismiss {m.group(1)} names no finding of this verdict file (its findings: {', '.join(ids) or 'none'})")
        out[m.group(1)] = m.group(2).strip()
    return out


def render_verdict_evidence(evidence):
    clipped = evidence[:600] + ('...' if len(evidence) > 600 else '')
    # ascii() supplies the escape for a single character. Omit its surrounding quotes.
    return ''.join(ascii(char)[1:-1] if char == '\\' or not char.isprintable() else char for char in clipped)


def check_verdict(v, rules, asked, sha, label):
    """Return (asked ids that are not pass after the Lead's rulings, findings); refuse a verdict file outside the form."""
    def bad(msg):
        fail(f'refused verdict {label}: {msg}')
    if not isinstance(v, dict) or not {'answers', 'notes', 'review_sha'} <= set(v) <= {'answers', 'findings', 'notes', 'review_sha'}:
        bad('keys must be exactly review_sha, answers, notes and optionally findings')
    if not sha_eq(v['review_sha'], sha):
        bad(f'review_sha must be the submitted commit {sha}')
    if not isinstance(v['notes'], list) or not all(isinstance(n, str) for n in v['notes']):
        bad('notes must be a list of text')
    found = v.get('findings', [])
    if not isinstance(found, list) or not all(isinstance(f, dict) and sorted(f) == ['consequence', 'location', 'trigger']
                                              and all(text(x) for x in f.values()) for f in found):
        bad('findings must be a list of objects with exactly location, trigger and consequence, each non-empty text')
    if not isinstance(v['answers'], list):
        bad('answers must be a list')
    got = {}
    for x in v['answers']:
        if not isinstance(x, dict) or sorted(x) != ['answer', 'evidence', 'id'] or not isinstance(x['evidence'], str):
            bad('each answer needs exactly id, answer and evidence (text)')
        i, ans = x['id'], x['answer']
        if not isinstance(i, str) or i not in asked:
            bad(f'id {i!r} was not asked')
        if i in got:
            bad(f'id {i} has more than one answer')
        if ans not in ('pass', 'fail', 'uncertain'):
            bad(f'{i}: answer must be pass, fail or uncertain')
        if ans != 'pass' and not x['evidence'].strip():
            bad(f'{i}: the answer {ans} needs evidence')
        if ans == 'uncertain' and i not in rules:
            # Keep the first refusal and include the evidence for other ids that also need a ruling.
            unruled = {}
            for answer in v['answers']:
                if not isinstance(answer, dict) or sorted(answer) != ['answer', 'evidence', 'id']:
                    continue
                aid, evidence = answer['id'], answer['evidence']
                if (isinstance(aid, str) and aid in asked and aid not in rules and aid not in got
                        and answer['answer'] == 'uncertain' and text(evidence)):
                    unruled.setdefault(aid, evidence)
            evidence_lines = ''.join(
                f'\n{aid} evidence: {render_verdict_evidence(evidence)}'
                for aid, evidence in unruled.items()
            )
            bad(f'{i}: an uncertain answer needs --rule {i}=pass:REASON or --rule {i}=fail:REASON{evidence_lines}')
        got[i] = ans
    missing = [i for i in asked if i not in got]
    if missing:
        bad(f"asked ids without an answer: {', '.join(missing)}")
    wrong = [i for i in rules if got.get(i) != 'uncertain']
    if wrong:
        bad(f"--rule names an answer that is not uncertain: {', '.join(wrong)}")
    return [i for i in asked if (rules[i][0] if got[i] == 'uncertain' else got[i]) != 'pass'], found


def fix_diff_marks(primary, prev, sha, ids, findings):
    """Compare finding paths with `git diff --name-only --no-renames --ignore-submodules=none -z prev sha --`.

    Trim the location, cut before the first colon followed by a digit, replace
    backslashes with slashes and drop a leading ./ before testing membership.
    Render non-printable paths as JSON strings.
    """
    if not is_full_sha(prev):
        return ['fix diff unavailable']
    try:
        diff = run_git_bytes(primary, 'diff', '--name-only', '--no-renames', '--ignore-submodules=none',
                             '-z', prev, sha, '--', check=False)
    except OSError:
        return ['fix diff unavailable']
    if diff.returncode:
        return ['fix diff unavailable']
    changed = set(diff.stdout.decode('utf-8', errors='surrogateescape').split('\0'))
    changed.discard('')
    marks = []
    for fid, finding in zip(ids, findings):
        path = re.split(r':(?=\d)', finding['location'].strip(), maxsplit=1)[0].replace('\\', '/').removeprefix('./')
        if path not in changed:
            display = path if path.isprintable() else json.dumps(path)
            marks.append(f'outside fix diff: {fid} {display}')
    return marks


def require_dismissal_links(rows, change, marks, dismiss):
    if marks == ['fix diff unavailable']:
        missing = {fid: f'{fid}: {marks[0]}' for fid in dismiss}
    else:
        missing = {}
        for mark in marks:
            fid = mark.removeprefix('outside fix diff: ').partition(' ')[0]
            if fid in dismiss:
                missing[fid] = mark
    if not missing:
        return

    prefix = f'repairs {change}: '
    for row in rows:
        follow, ruling = row.get('ticket'), row.get('ruling')
        if ((row.get('event'), row.get('flow')) != ('DECISION', 'rule') or not text(follow) or follow == change
                or not isinstance(ruling, str) or not ruling.startswith(prefix)):
            continue
        suffix = ruling[len(prefix):]
        match = re.match(r'F[0-9]+', suffix)
        if (match and match[0] in missing and not suffix[match.end():match.end() + 1].isdigit()
                and derive(rows, follow)['state'] in LIVE + ('READY', 'PROMOTED')):
            del missing[match[0]]
            if not missing:
                return
    lines = ['refused: marked dismissals require recorded follow-up links']
    for fid, mark in missing.items():
        lines.extend((mark, '  flow.py plan FILE',
                      f'  flow.py rule "repairs {change}: {fid} <what it repairs>" --change <follow-up id>'))
    fail('\n'.join(lines))


def cmd_verdict(a, primary, sdir):
    with locked(sdir):
        rows = iter_ledger_unlocked(sdir)
        s = expect(rows, a.change, ('REVIEWING', 'CHECKING'))
        d, sha, rules = s['review'], s['sha'].lower(), parse_rules(a.rule)
        task = d['task_id']
        if not sha_eq(d.get('review_sha'), sha) or not d.get('asked'):
            fail(f'refused: review {task} does not ask criteria about the submitted commit {sha}')
        raw, v = read_json(a.file)
        failed, found = check_verdict(v, rules, list(d.get('asked') or []), sha, a.file)
        ids = [f"F{s['found'] + n}" for n in range(1, len(found) + 1)]
        dismiss = parse_dismiss(a.dismiss, ids)
        blocking = [i for i in ids if i not in dismiss]
        verdict = 'REWORK' if failed or blocking else 'APPROVED'
        rcpt = [('ticket', a.change), ('task_id', task), ('status', verdict), ('review_sha', sha), ('flow', 'verdict')]
        rev = [('ticket', a.change), ('task_id', task), ('candidate_sha', sha), ('verdict', verdict), ('flow', 'verdict'),
               ('failed', failed), ('findings', blocking), ('dismissed', [i for i in ids if i in dismiss]),
               ('verdict_sha256', sha256_bytes(raw)),
               *([('progress', True)] if verdict == 'REWORK' and s['state'] == 'REVIEWING' and s['reviews'] == 2
                 and len(failed) + len(blocking) < len(s['failed']) + len(s['findings']) else [])]
        with_receipt = rows + [dict(rcpt, event='RECEIPT')]
        review_row = dict(rev, event='REVIEW')
        _, err = resolve_review(with_receipt, a.change, sha, pending_review=review_row)
        if err:
            fail(f'refused: {err}')
        marks = fix_diff_marks(primary, s['judged_sha'], sha, ids, found) if s['reviews'] >= 2 and s['judged_sha'] else []
        require_dismissal_links(rows, a.change, marks, dismiss)
        # Preview holds the same state lock and checks queuing and review provenance without writing.
        if a.dry_run:
            load_queue_unlocked(sdir)
            state = derive(with_receipt + [review_row], a.change)['state']
        else:
            # Store per-task verdicts, rulings and findings (with dismissals) before recording RECEIPT and REVIEW.
            write_bytes(stored(sdir, 'verdicts', task), raw)
            write_json(stored(sdir, 'rulings', task), {i: {'outcome': o, 'reason': w} for i, (o, w) in rules.items()})
            write_json(stored(sdir, 'findings', task), {i: dict(f, dismissed=dismiss.get(i)) for i, f in zip(ids, found)})
            append_event_unlocked(sdir, 'RECEIPT', rcpt)
            append_event_unlocked(sdir, 'REVIEW', rev)
            state = derive(iter_ledger_unlocked(sdir), a.change)['state']
    label = '[verdict] (dry run)' if a.dry_run else '[verdict]'
    print(f'{label} {a.change} {verdict} -> {state}' + (f" failed={','.join(failed)}" if failed else '')
          + (f" findings={','.join(blocking)}" if blocking else ''))
    for mark in marks:
        print(mark)
    if state == 'REWORK' and s['reviews'] == 2:
        print(f'{a.change} has fewer ids open than after its first review: one more fix round, then a last review.')
    if state == 'FLAGGED':
        print(f'{a.change} stays on the integration branch. Plan a repair change, then link it: '
              f'flow.py rule "repairs {a.change}: <ids it repairs>" --change <repair id>')
    return 0


def cmd_stop(a, primary, sdir):
    if not text(a.reason):
        fail('--reason must be non-empty text')
    with locked(sdir):
        rows = iter_ledger_unlocked(sdir)
        s = expect(rows, a.change, LIVE + ('READY',))
        q_path, q = load_queue_unlocked(sdir)
        fields = [('ticket', a.change), ('reason', a.reason), ('flow', 'stop')]
        if s['first']:
            slot, branch = s['first'].get('slot'), s['first'].get('branch')
            last = next((r for r in reversed(rows) if r.get('event') == 'DISPATCH' and r.get('slot') == slot
                         and role_kind(r.get('role')) == 'writer' and not r.get('read_only')), {})
            if text(slot) and text(branch) and last.get('ticket') == a.change:
                tip = run_git(primary, 'show-ref', '--verify', '--hash', f'refs/heads/{branch}', check=False)
                if tip.returncode == 0:
                    fields.extend((('slot', slot), ('branch', branch), ('head', tip.stdout.strip())))
        freed = [n for n, ls in q['slots'].items() if isinstance(ls, dict) and ls.get('status') == 'IN_PROGRESS'
                 and ls.get('ticket_id') == a.change]
        for n in freed:
            for k in RELEASE_KEYS:
                q['slots'][n].pop(k, None)
            q['slots'][n].update(status='IDLE', reason=f'flow stop {a.change}')
        if freed:
            write_json(q_path, q)
        append_event_unlocked(sdir, 'BLOCKED', fields)
    print(f"[stop] {a.change} STOPPED released={','.join(freed) or 'none'}")
    return 0


def planned(sdir, rows):
    cdir = os.path.join(sdir, 'contracts')
    files = {n[:-5] for n in (os.listdir(cdir) if os.path.isdir(cdir) else []) if n.endswith('.json') and ID_RE.match(n[:-5])}
    return sorted(files | recorded_changes(rows))


def lead_rulings(rows):
    """Keep global rulings since the last charter and all change rulings, in ledger append order."""
    global_lines, change_lines = [], {}
    for r in rows:
        if r.get('event') != 'DECISION':
            continue
        if r.get('flow') == 'charter':
            global_lines.clear()
        elif r.get('flow') == 'rule':
            ts, ruling = r.get('ts'), r.get('ruling')
            if 'ticket' in r:
                change_lines.setdefault(r['ticket'], []).append(f'  rule {ts}: {ruling}')
            else:
                global_lines.append(f'rule {ts} -: {ruling}')
    return global_lines, change_lines


def outage_notes(rows, change):
    """Lines for rounds that changed model: writer handovers, replaced reviews and fallback reviews."""
    models = {r.get('task_id'): r.get('model') for r in rows if r.get('event') == 'DISPATCH' and r.get('ticket') == change}
    for r in rows:
        if r.get('event') != 'DISPATCH' or r.get('ticket') != change or not isinstance(r.get('flow'), str):
            continue
        old = r.get('replaces')
        if r['flow'] == 'handover':
            yield f"  handover {old} ({models.get(old)}) -> {r.get('task_id')} ({r.get('model')}): {flat(r.get('reason'))}"
        elif r['flow'] == 'review' and old:
            yield f"  review replaced {old} ({models.get(old)}) -> {r.get('task_id')} ({r.get('model')})"
        if r['flow'] == 'review' and text(r.get('fallback')):
            yield f"  fallback review {r.get('task_id')} ({r.get('model')}, not family-independent): {flat(r['fallback'])}"


def fallback_promoted(rows, since=0):
    """PROMOTED changes approved by a fallback review whose approval or promotion was recorded after ledger index `since`."""
    arrived = {t for i, r in enumerate(rows) if i >= since and r.get('event') == 'PROMOTE' and isinstance(r.get('tickets'), dict)
               for t in r['tickets']}
    out = []
    for change in sorted(recorded_changes(rows)):
        s = derive(rows, change)
        if s['state'] == 'PROMOTED' and s['fallback'] and (change in arrived or s['verdicts'][-1] >= since):
            out.append(change)
    return out


def change_notes(s, rulings):
    if s['state'] == 'STOPPED':
        yield f"  stopped: {flat(s['stop_reason'])}"
    if s['state'] == 'FLAGGED':
        yield f"  flagged: failed={','.join(s['failed']) or '-'} findings={','.join(s['findings']) or '-'}"
    yield from rulings


def awaited_handle(rows, change, task):
    """Use the last DECISION what=handle for the awaited change and task in ledger append order."""
    if task != '-':
        for r in reversed(rows):
            if (r.get('event') == 'DECISION' and r.get('what') == 'handle'
                    and r.get('ticket') == change and r.get('task_id') == task):
                return r.get('handle') or '-'
    return '-'


def charter_revision_path(sdir, digest):
    if isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest):
        return os.path.join(sdir, 'charter_revisions', f'{digest}.md')
    return None


def direction(sdir, rows, changes, primary=None):
    """List verdict paths in review DISPATCH append order, even before the REVIEW row is recorded."""
    path = os.path.join(sdir, 'charter.md')
    charter = next((r for r in reversed(rows) if (r.get('event'), r.get('flow')) == ('DECISION', 'charter')), None)
    raw = None
    if os.path.isfile(path):
        with open(path, 'rb') as f:
            raw = f.read()
    out = []
    missing = 'charter: none'
    if charter is not None:
        digest = charter.get('charter_sha256')
        if raw is None or sha256_bytes(raw) != digest:
            out.append('charter.md differs from the recorded charter')
            path = charter_revision_path(sdir, digest)
            raw = matching_bytes(path, digest)
            missing = f'charter: recorded charter {digest} not found'
    if raw is None:
        out.append(missing)
    else:
        out.extend([f'charter: {path}', *raw.decode('utf-8', errors='replace').splitlines()[:12]])
    global_lines, change_lines = lead_rulings(rows)
    out.extend(global_lines)
    for n, s in changes.items():
        slot = (s['first'] or {}).get('slot') or '-'
        out.append(f"{n} state={s['state'] or 'UNPLANNED'} slot={slot} sha={s['sha'] or '-'}")
        out.extend(change_notes(s, change_lines.get(n, ())))
        for r in rows:
            if r.get('ticket') == n and r.get('event') == 'DISPATCH' and r.get('flow') == 'review':
                path = stored(sdir, 'verdicts', r['task_id'])
                if os.path.isfile(path):
                    out.append(f'  verdict: {path}')
        if s['state'] in ('REVIEWING', 'CHECKING') and primary is not None:
            waiting = verdict_file(primary, s['review'].get('task_id'))
            if os.path.isfile(waiting):
                out.append(f'  verdict file not yet recorded: {waiting}')
    print(*out, sep='\n')


def cmd_next(a, primary, sdir):
    rows = iter_ledger_unlocked(sdir)
    names = planned(sdir, rows)
    if a.change:
        if a.change not in names:
            fail(f'no contract for {a.change}')
        names = [a.change]
    changes = {}
    for n in names:
        s = derive(rows, n)
        settled = s['state'] in ('PROMOTED', 'STOPPED') or (s['state'] == 'FLAGGED' and repaired(rows, n))
        if not settled or a.change or a.all:
            changes[n] = s
    if a.direction:
        direction(sdir, rows, changes, primary)
    now = datetime.datetime.now().astimezone()

    def mins(ts):
        d = datetime.datetime.fromisoformat(ts) if ts else None
        return f'{int((now - (d if d.tzinfo else d.astimezone())).total_seconds() // 60)}m' if d else '-'
    for n, s in changes.items():
        st = s['state']
        waits = (s['review'] if st in ('REVIEWING', 'CHECKING') else s['writer'] if st in ('BUILDING', 'FIXING') else None) or {}
        task = waits.get('task_id', '-')
        step = {'STOPPED': 'none', 'PROMOTED': 'none'}.get(st) or (
            ('none' if repaired(rows, n) else 'repair') if st == 'FLAGGED' else allowed(s))
        print(f"{n} state={st or 'UNPLANNED'} next={step} waits={task} handle={awaited_handle(rows, n, task)} "
              f"in_state={mins(s['since'])} since_start={mins((s['first'] or {}).get('ts'))} "
              f"builds={s['builds']} reviews={s['reviews']}" + (f" lane={s['lane']}" if s['lane'] else ''))
    if not a.change:
        waiting = unreviewed_changes(rows)
        if waiting:
            print(f"unreviewed or flagged on the integration branch: {len(waiting)} ({', '.join(waiting)})")
    return 0


def cmd_charter(a, primary, sdir):
    try:
        with open(a.file, 'rb') as f:
            raw = f.read(CHARTER_MAX + 1)
    except OSError as e:
        fail(f'cannot read {a.file}: {e}')
    if len(raw) > CHARTER_MAX:
        fail(f'{a.file} is larger than 16 KB')
    try:
        raw.decode('utf-8')
    except UnicodeDecodeError as e:
        fail(f'{a.file} is not UTF-8 text: {e}')
    path, digest = os.path.join(sdir, 'charter.md'), sha256_bytes(raw)
    with locked(sdir):
        load_queue_unlocked(sdir)
        write_bytes(charter_revision_path(sdir, digest), raw)
        append_event_unlocked(sdir, 'DECISION', [('what', 'flow charter'), ('flow', 'charter'), ('charter_sha256', digest)])
        write_bytes(path, raw)
    print(f'[charter] {path} sha256={digest}')
    return 0


def cmd_rule(a, primary, sdir):
    ruling = a.text.strip()
    if len(ruling.splitlines()) != 1 or len(ruling) > 300:
        fail(f'a ruling must be one non-empty line of at most 300 characters (got {len(ruling.splitlines())} line(s), '
             f'{len(ruling)} characters)')
    with locked(sdir):
        if a.change:
            # A repair is linked to the change it repairs before or after it lands, also once it is promoted.
            linking = ('PROMOTED',) if ruling.startswith('repairs ') else ()
            expect(iter_ledger_unlocked(sdir), a.change, LIVE + ('READY', 'LANDED', 'CHECKING') + linking)
        # Global rulings omit ticket; change rulings record it in the same DECISION type.
        append_event_unlocked(sdir, 'DECISION', [*([('ticket', a.change)] if a.change else []), ('what', 'flow rule'), ('flow', 'rule'),
                                                 ('ruling', ruling)])
    print(f"[rule] {a.change or '-'}: {ruling}")
    return 0


def git_ok(cwd, *args):
    return run_git(cwd, *args, check=False).returncode == 0


def merge_all(primary, head, shas):
    """Build the candidate without a working tree, index or ref: for each approved commit in the given order, a merge commit of
    the running head (first parent) and the commit with the tree `git merge-tree --write-tree` gives for them, the commit
    `git merge --no-ff` would make. Refused on a missing merge base with head or on a conflict."""
    for ch, sha in shas.items():
        mb = run_git(primary, 'merge-base', head, sha, check=False)
        if mb.returncode != 0 or not mb.stdout.strip():
            fail(f'refused: {ch} ({sha[:12]}) has no merge base with target head {head[:12]}; nothing was landed')
    # Dates fixed by the inputs: the same head and approved commits give the same merge SHAs, so a later land of the same
    # list builds the candidate whose stored gate result and owner decisions it can reuse.
    ts = max(int(t) for t in run_git(primary, 'show', '-s', '--format=%ct', head, *shas.values()).stdout.split())
    env = dict(os.environ, GIT_AUTHOR_DATE=f'{ts} +0000', GIT_COMMITTER_DATE=f'{ts} +0000')
    cand = head
    for ch, sha in shas.items():
        mt = run_git(primary, 'merge-tree', '--write-tree', '-z', '--name-only', '--no-messages', cand, sha, check=False)
        tree, *paths = mt.stdout.split('\0')  # the merged tree, then the conflicting paths
        if mt.returncode == 1:
            fail(f"refused: merging {ch} conflicts in: {', '.join(filter(None, paths))}; nothing was landed")
        if mt.returncode:
            fail(f'git merge-tree failed: {flat(mt.stderr or mt.stdout)[:300]}')
        cand = run_git(primary, 'commit-tree', tree, '-p', cand, '-p', sha, '-m', f'Merge {ch} ({sha[:12]}) by flow.py land',
                       env=env).stdout.strip()
    return cand


def gate_kept(primary, sdir, cand, base=None):
    """True when a passing gate receipt already exists for cand's tree under the current trusted config and gate command.

    With base, the receipt must also come from a gate run on that base. Release asks for it: a gate that selects its
    checks from the base..candidate diff proves only that range, and the receipt key holds no base.
    """
    cfg, cfg_sha, gov_ref = load_trusted_governance(primary, allow_uncommitted_team=False)
    _, pp_sha, _, gs_sha = load_trusted_hooks(primary, cfg, gov_ref, sdir)
    cmd_sha = compute_gate_cmd_sha(cfg, pp_sha, gs_sha)
    tree_sha = run_git(primary, 'rev-parse', '--verify', f'{cand}^{{tree}}').stdout.strip()
    _, receipt, err = read_gate_receipt(sdir, tree_sha, cfg_sha, cmd_sha)
    return err is None and (base is None or sha_eq(receipt.get('base_sha'), base))


def cmd_land(a, primary, sdir):
    cfg = trusted_cfg(primary, sdir)
    integration = str(cfg.get('integration_branch') or cfg.get('default_branch') or 'main')
    target = a.target or integration
    policy = policy_of(cfg)
    if len(set(a.changes)) != len(a.changes):
        fail('refused: a change is named more than once')
    with locked(sdir):
        rows = iter_ledger_unlocked(sdir)
        shas, early, settled = {}, {}, []
        for ch in a.changes:
            cur = derive(rows, ch)
            if cur['state'] in ON_TARGET + ('PROMOTED',) and len(a.changes) > 1:
                settled.append(ch)  # recorded by an earlier, interrupted land of this batch
                continue
            if policy is not None and cur['state'] == 'SUBMITTED' and not cur['reviews']:
                early[ch] = cur  # a candidate for landing before its review, decided below
            else:
                cur = expect(rows, ch, ('READY',))
            shas[ch] = cur['sha']
    if not shas:
        fail(f"refused: {', '.join(settled)} already on the target; nothing to land")
    if early:
        head_now = run_git(primary, 'rev-parse', '--verify', f'refs/heads/{integration}^{{commit}}').stdout.strip()
        # Counted from promotion records, so a land interrupted before its rows still counts.
        waiting = [w for w in open_unreviewed(primary, rows, integration, head_now) if w[0] not in early]
        if target != integration or target.lower() in {b.lower() for b in validate_protected_branches(cfg)}:
            fail(f"refused: {', '.join(early)} not reviewed; a change lands before its review only on the unprotected "
                 f'integration branch {integration!r}')
        for ch, cur in early.items():
            # Recomputed from the diff: the ledger cannot lower the lane, and a lane the Lead raised stays raised.
            lane, why = lane_of(primary, cfg, cur['first']['base_sha'], cur['sha'], forced=cur['raised'])
            if lane == 'light' and cur['lane'] != 'light':
                lane, why = 'strict', 'submit recorded the strict lane'
            if lane != 'light':
                fail(f'refused: {ch} is SUBMITTED on the strict lane ({why}); allowed: review')
        if len(waiting) + len(early) > policy['max_unreviewed']:
            fail(f"refused: {len(waiting)} unreviewed change(s) are on {target} ({', '.join(w[0] for w in waiting) or 'none'}) and "
                 f"policy.max_unreviewed is {policy['max_unreviewed']}; run flow.py cover and record the verdicts first")
    head = run_git(primary, 'rev-parse', '--verify', f'refs/heads/{target}^{{commit}}').stdout.strip()
    tickets, cand = ','.join(f'{ch}={sha}' for ch, sha in shas.items()), head

    def landed(ch, sha):  # on the target already, promoted by slots.py promote or by a land stopped before its rows
        return git_ok(primary, 'merge-base', '--is-ancestor', sha, head) and any(
            r.get('event') == 'PROMOTE' and r.get('target_branch') == target and isinstance(r.get('tickets'), dict)
            and sha_eq(r['tickets'].get(ch), sha) for r in rows)

    # Pass the candidate, expected target head, change-to-SHA map and caller options to promote.
    def pargs(dry):
        return argparse.Namespace(repo=a.repo, primary=a.primary, candidate=cand, expected_head=head, ticket=None, tickets=tickets,
                                  target=a.target, allow_governance_change=a.allow_governance_change, dry_run=dry,
                                  unreviewed=','.join(early))
    if not all(landed(ch, sha) for ch, sha in shas.items()):
        cand = next(iter(shas.values()))
        if len(shas) > 1 or not git_ok(primary, 'merge-base', '--is-ancestor', head, cand):
            cand = merge_all(primary, head, shas)
        try:
            audit_promotion_commits(primary, cand, head, shas, rows, frozenset(early))
            # A land of light-lane changes alone runs no gate: each passed the fast check, and release gates the branch.
            if set(shas) - set(early) and not gate_kept(primary, sdir, cand):
                slots.run_gate(argparse.Namespace(repo=a.repo, primary=a.primary, candidate=cand, base=head, ticket=None, tickets=tickets))
            slots.run_promote(pargs(a.dry_run))
        except SystemExit:  # the gate or promote refused, and said why
            kept = 'READY or SUBMITTED' if early else 'READY'
            print(f"[land] {','.join(shas)} still {kept}: land again, or stop with flow.py stop CHANGE --reason TEXT", file=sys.stderr)
            raise
    if not a.dry_run:
        with locked(sdir):
            for ch, sha in shas.items():
                # One flow: land DECISION per change, even if promotion was already recorded.
                mark = [('landed_sha', sha), ('unreviewed', True)] if ch in early else [('approved_sha', sha)]
                append_event_unlocked(sdir, 'DECISION', [('ticket', ch), ('what', f'flow land {ch}'), ('flow', 'land'),
                                                         *mark, ('candidate_sha', cand), ('target_branch', target)])
    word = 'dry-run PASS' if a.dry_run else 'LANDED' if len(early) == len(shas) else 'PROMOTED'
    fell_back = [ch for ch in shas if ch not in early and derive(rows, ch)['fallback']]
    print(f"[land] {','.join(shas)} {word} target={target} candidate={cand}" + (f" unreviewed={','.join(early)}" if early else '')
          + (f" fallback_review={','.join(fell_back)}" if fell_back else ''))
    return 0


def open_unreviewed(primary, rows, target, head):
    """Changes that landed on target before review, are still in head and hold neither an approved review nor a repair.

    Read from PROMOTE rows, which only promotion writes, and git ancestry. Derived states are not trusted here.
    """
    out = []
    for row in rows:
        if row.get('event') != 'PROMOTE' or row.get('target_branch') != target or not isinstance(row.get('unreviewed'), list):
            continue
        for change in row['unreviewed']:
            sha = (row.get('tickets') or {}).get(change)
            if not isinstance(change, str) or not is_full_sha(sha) or not git_ok(primary, 'merge-base', '--is-ancestor', sha, head):
                continue  # no longer on the branch
            if resolve_review(rows, change, sha)[1] is None or repaired_on(primary, rows, change, sha, head):
                continue
            out.append((change, sha))
    return out


def repaired_on(primary, rows, change, sha, head):
    """True when a review rejected this change at sha and a reviewed change on head names it in a `repairs <change>:` ruling."""
    if latest_review_index(rows, change, sha) is None:
        return False  # never reviewed: a repair cannot stand in for the review itself
    prefix = f'repairs {change}:'
    for row in rows:
        follow, ruling = row.get('ticket'), row.get('ruling')
        if ((row.get('event'), row.get('flow')) != ('DECISION', 'rule') or not text(follow) or follow == change
                or not isinstance(ruling, str) or not ruling.startswith(prefix)):
            continue
        cur = derive(rows, follow)
        if (cur['state'] == 'PROMOTED' and is_full_sha(cur['sha']) and git_ok(primary, 'merge-base', '--is-ancestor', cur['sha'], head)
                and resolve_review(rows, follow, cur['sha'])[1] is None):
            return True
    return False


def cmd_release(a, primary, sdir):
    """Check that the integration head may leave: each change that landed before review holds an approved review chain or
    is repaired by a reviewed change on the branch, and the head's tree holds a passing gate receipt (the gate runs if not).

    It reads PROMOTE rows, which only promotion writes, and git ancestry. Derived states are not trusted here.
    """
    cfg = trusted_cfg(primary, sdir)
    target = str(cfg.get('integration_branch') or cfg.get('default_branch') or 'main')
    if os.path.exists(os.path.join(sdir, JOURNAL_FILENAME)):
        fail(f'refused: a promotion was interrupted; run check.py --reconcile first')
    head = run_git(primary, 'rev-parse', '--verify', f'refs/heads/{target}^{{commit}}').stdout.strip()
    with locked(sdir):
        rows = iter_ledger_unlocked(sdir)

    def on_head(sha):
        return is_full_sha(sha) and git_ok(primary, 'merge-base', '--is-ancestor', sha, head)
    problems = [f"FAIL review: {change}@{sha[:12]} is {derive(rows, change)['state']}"
                for change, sha in open_unreviewed(primary, rows, target, head)]
    # Commits after the last recorded promotion in this history did not come through land.
    last = next((r['candidate_sha'] for r in reversed(rows) if r.get('event') == 'PROMOTE' and r.get('target_branch') == target
                 and on_head(r.get('candidate_sha'))), None)
    if last is not None and not sha_eq(last, head):
        count = run_git(primary, 'rev-list', '--count', f'{last}..{head}').stdout.strip()
        problems.append(f'FAIL history: {count} commit(s) after the last recorded promotion {last[:12]} did not come through flow.py land')
    if problems:
        print(*problems, sep='\n')
        print(f'[release] {target} {head} REFUSED: run flow.py cover, record the verdicts and repair flagged changes')
        return 1
    # The base gives a diff-aware gate the whole range since the last release, never an empty one.
    prior = next((r['released_sha'] for r in reversed(rows) if (r.get('event'), r.get('flow')) == ('DECISION', 'release')
                  and on_head(r.get('released_sha')) and not sha_eq(r['released_sha'], head)), None)
    prior = prior or next((r['expected_head'] for r in rows if r.get('event') == 'PROMOTE' and r.get('target_branch') == target
                           and on_head(r.get('expected_head')) and not sha_eq(r['expected_head'], head)), None)
    prior = prior or (run_git(primary, 'rev-list', '--max-parents=0', head).stdout.split() or [head])[-1]
    # A receipt for this tree from another base (a land, or a zero-diff baseline run) does not stand in for it.
    if not gate_kept(primary, sdir, head, prior):
        slots.run_gate(argparse.Namespace(repo=a.repo, primary=a.primary, candidate=head, base=prior, ticket='RELEASE', tickets=None))
    last = max((i for i, r in enumerate(rows) if (r.get('event'), r.get('flow')) == ('DECISION', 'release')), default=0)
    fell_back = fallback_promoted(rows, last)
    if fell_back:
        print(f"[release] promoted on a fallback review (not family-independent): {', '.join(fell_back)}")
    if not a.dry_run:
        with locked(sdir):
            append_event_unlocked(sdir, 'DECISION', [('what', f'flow release {target}'), ('flow', 'release'),
                                                     ('released_sha', head), ('target_branch', target)])
    print(f"[release] {target} {head} {'dry-run PASS' if a.dry_run else 'PASS'}")
    return 0


def when(ts):
    d = datetime.datetime.fromisoformat(ts)
    return d if d.tzinfo else d.astimezone()


def cmd_report(a, primary, sdir):
    rows = iter_ledger_unlocked(sdir)
    names, ready, first, runs = planned(sdir, rows), [], 0, 0
    global_lines, change_lines = lead_rulings(rows)
    one_family = False
    dispatches, one_family_verdicts = {}, {}
    for i, row in enumerate(rows):
        event = row.get('event')
        task = row.get('task_id')
        ticket = row.get('ticket')
        if event == 'RUN_START':
            harness = row.get('harness')
            one_family = isinstance(harness, str) and bool(harness.strip()) and not run_is_cross_family(row)
        elif event == 'DISPATCH' and isinstance(task, str):
            dispatches[task] = row
        elif event == 'REVIEW' and one_family and isinstance(ticket, str):
            dispatch = dispatches.get(task) if isinstance(task, str) else None
            model = None
            if dispatch and dispatch.get('ticket') == ticket and role_kind(dispatch.get('role')) == 'review':
                model = dispatch.get('model')
            one_family_verdicts[ticket] = i, model
    reached = {'light': [], 'strict': []}  # minutes from start to the integration branch, by lane
    for n in names:
        s = derive(rows, n)
        t0 = (s['first'] or {}).get('ts')
        m = {k: int((when(s['at'][k]) - when(t0)).total_seconds() // 60) if t0 and k in s['at'] else None
             for k in ('READY', 'PROMOTED', 'LANDED')}
        ready += [] if m['READY'] is None else [m['READY']]
        first += s['reviews'] == 1 and (m['READY'] is not None or (m['LANDED'] is not None and s['state'] == 'PROMOTED'))
        runs += s['builds'] - s['own'] + s['reviews'] + s['handovers'] + s['replaced']  # --self builds are no model runs
        to = {k: '-' if v is None else f'{v}m' for k, v in m.items()}
        on_branch = m['LANDED'] if m['LANDED'] is not None else m['PROMOTED']
        if s['lane'] and on_branch is not None:
            reached[s['lane']].append(on_branch)
        route = f" lane={s['lane']} to_landed={to['LANDED']}" if s['lane'] else ''
        print(f"{n} to_ready={to['READY']} to_promoted={to['PROMOTED']} builds={s['builds']} reviews={s['reviews']} "
              f"fix_round={'yes' if s['builds'] > 1 else 'no'} state={s['state'] or 'UNPLANNED'}{route}")
        if n in one_family_verdicts:
            i, reviewer = one_family_verdicts[n]
            print(f'  one-family review: writer_models={json.dumps(writer_models(rows[:i], n))} '
                  f'reviewer_model={json.dumps(reviewer)}')
        for i in s['verdicts']:
            task = rows[i].get('task_id')
            if not task:
                continue
            # Measure family overlap before this REVIEW in ledger order, using the last
            # preceding RUN_START's recorded lead_family.
            prefix = rows[:i]
            run, _ = active_run_slice(prefix)
            run = run or {}
            family = run.get('lead_family')
            suffix = ''
            if isinstance(family, str) and family != 'unknown' and family in writer_families(prefix, n):
                suffix = ' (Lead family = writer family)'
            fpath = stored(sdir, 'findings', task)
            if os.path.isfile(fpath):
                for fid, info in read_json(fpath, None)[1].items():
                    if info.get('dismissed'):
                        print(f"  dismissed {fid}: {flat(info['dismissed'])}{suffix}")
            rpath = stored(sdir, 'rulings', task)
            if os.path.isfile(rpath):
                for cid, info in read_json(rpath, None)[1].items():
                    print(f"  ruling {cid}={info['outcome']}: {flat(info['reason'])}{suffix}")
        for line in outage_notes(rows, n):
            print(line)
        for line in change_notes(s, change_lines.get(n, ())):
            print(line)
    for line in global_lines:
        print(line)
    # One cover batch is one reviewer session, however many changes it reviews.
    runs -= sum(len(r['changes']) - 1 for r in rows if (r.get('event'), r.get('flow')) == ('DECISION', 'cover')
                and isinstance(r.get('changes'), list) and r['changes'])
    median = f'{statistics.median(ready):g}m' if ready else '-'
    mode_suffix = ' latest_review_mode=one-family' if one_family else ''
    fell_back = fallback_promoted(rows)
    if fell_back:
        mode_suffix += f" promoted_on_fallback_review={len(fell_back)} ({', '.join(fell_back)})"
    print(f'total (whole ledger) changes={len(names)} model_runs={runs} median_to_ready={median} '
          f'approved_at_first_review={first}{mode_suffix}')
    if any(reached.values()):
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                targets = (policy_of(load_trusted_governance(primary)[0]) or {}).get('targets_minutes', {})
        except SystemExit:
            targets = {}
        for lane, minutes in reached.items():
            if minutes:
                target = targets.get(lane)
                over = f' target={target}m over_target={sum(1 for v in minutes if v > target)}' if target else ''
                print(f'lane {lane}: changes={len(minutes)} median_to_integration={statistics.median(minutes):g}m{over}')
        waiting = unreviewed_changes(rows)
        print(f"unreviewed or flagged on the integration branch: {len(waiting)}" + (f" ({', '.join(waiting)})" if waiting else ''))
    return 0


VERBS = {'plan': cmd_plan, 'start': cmd_start, 'submit': cmd_submit, 'review': cmd_review, 'verdict': cmd_verdict,
         'fix': cmd_fix, 'stop': cmd_stop, 'next': cmd_next, 'charter': cmd_charter, 'rule': cmd_rule, 'land': cmd_land,
         'cover': cmd_cover, 'release': cmd_release, 'report': cmd_report, 'handover': cmd_handover}


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding='utf-8', errors='replace')
    p = argparse.ArgumentParser(prog='flow.py', description='Refinery flow driver: changes from a fixed contract to the target branch.')
    p.add_argument('--repo', default='.')
    p.add_argument('--primary', default=None)
    sub = p.add_subparsers(dest='verb', required=True)
    sub.add_parser('plan').add_argument('file')
    sub.add_parser('charter').add_argument('file')
    for verb, opts in (('start', ('--slot', '--base')), ('submit', ('--sha',)), ('review', ('--model',)),
                       ('verdict', ('--file',)), ('fix', ('--slot',)), ('stop', ('--reason',))):
        sp = sub.add_parser(verb)
        sp.add_argument('change')
        for opt in opts:
            sp.add_argument(opt, required=True)
        if verb in ('start', 'fix'):
            mode = sp.add_mutually_exclusive_group(required=True)
            mode.add_argument('--model')
            mode.add_argument('--self', action='store_true')
        if verb in ('start', 'review', 'fix'):
            sp.add_argument('--task-id', default=None)
        if verb == 'review':
            sp.add_argument('--replace', action='store_true')
            sp.add_argument('--fallback', default=None)
        if verb == 'submit':
            sp.add_argument('--strict', action='store_true')
        if verb == 'verdict':
            sp.add_argument('--rule', action='append', default=[])
            # argparse treats --d as ambiguous and still accepts --di for --dismiss.
            sp.add_argument('--dismiss', action='append', default=[])
            sp.add_argument('--dry-run', action='store_true')
    sp = sub.add_parser('handover')
    sp.add_argument('change')
    sp.add_argument('--model', required=True)
    sp.add_argument('--reason', required=True)
    sp.add_argument('--task-id', default=None)
    sp = sub.add_parser('rule')
    sp.add_argument('text')
    sp.add_argument('--change', default=None)
    sp = sub.add_parser('land')
    sp.add_argument('changes', nargs='+')
    sp.add_argument('--target', default=None)
    sp.add_argument('--dry-run', action='store_true')
    sp.add_argument('--allow-governance-change', action='store_true')
    sp = sub.add_parser('cover')
    sp.add_argument('changes', nargs='*')
    sp.add_argument('--model', required=True)
    sp.add_argument('--fallback', default=None)
    sp = sub.add_parser('release')
    sp.add_argument('--dry-run', action='store_true')
    sp = sub.add_parser('next')
    sp.add_argument('change', nargs='?')
    sp.add_argument('--all', action='store_true')
    sp.add_argument('--direction', action='store_true')
    sub.add_parser('report')
    a = p.parse_args(argv)
    for change in [getattr(a, 'change', None), *(getattr(a, 'changes', None) or [])]:
        if change is not None and not ID_RE.match(change):
            fail(f'invalid change id {change!r}')
    primary = resolve_repo_context(a.repo, a.primary)['primary']
    # land, stop and release run one at a time, so no change is stopped between land's READY check and its promote
    # and nothing lands while release checks the branch.
    with file_lock(os.path.join(state_dir_of(primary), '.land.lock'), timeout=10800) if a.verb in ('land', 'stop', 'release') else contextlib.nullcontext():
        return VERBS[a.verb](a, primary, state_dir_of(primary))


if __name__ == '__main__':
    sys.exit(main())
