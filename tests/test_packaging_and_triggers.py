#!/usr/bin/env python3
"""Packaging, agentskills.io compliance, 0-hop T3 inline, standalone isolation, leak, and trigger evals."""
import datetime
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import unquote, urlsplit

from _roster_fixture import load_roster_module, use_roster


def _rmtree_force(path):
    def _onerr(fn, p, _exc):
        try:
            os.chmod(p, stat.S_IWRITE)
            fn(p)
        except OSError:
            pass
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_onerr)
    else:
        shutil.rmtree(path, onerror=_onerr)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILLS_DIR = os.path.join(REPO_ROOT, 'skills')
REFINERY_ENTRY = 'refinery/SKILL.md'
READING_PATHS = (
    # Name, files relative to skills/, word limit, reason to read
    ('T3 Code', (REFINERY_ENTRY,), 1100, 'Every refinery run on T3 Code'),
    ('Paseo', (REFINERY_ENTRY, 'refinery/references/adapters/paseo.md'), 1400,
     'Every refinery run on Paseo'),
    ('Claude Code', (REFINERY_ENTRY, 'refinery/references/adapters/claude-code.md'), 1400,
     'Every refinery run on Claude Code'),
    ('Codex CLI', (REFINERY_ENTRY, 'refinery/references/adapters/codex-cli.md'), 1400,
     'Every refinery run on Codex CLI'),
    ('Antigravity', (REFINERY_ENTRY, 'refinery/references/adapters/antigravity.md'), 1400,
     'Every refinery run on Antigravity'),
    ('T3 Code adapter', ('refinery/references/adapters/t3-code.md',), 148,
     'Roster or role arrays missing, or MCP tools absent'),
    ('Contract', ('refinery/references/contract.md',), 1110, 'Planning or starting a change'),
    ('Review', ('refinery/references/review.md',), 1045, 'Dispatching review, recording a verdict or starting a fix'),
    ('Escalation', ('refinery/references/escalation.md',), 1470, 'Handling an incident'),
    ('Adaptive path', ('refinery/references/adaptive.md',), 660, 'The trusted config has a policy'),
    ('Outage', ('refinery/references/outage.md',), 440, 'A model cannot run or only one family can'),
    ('Setup', ('refinery-init/SKILL.md',), 850, 'Invoking refinery-init'),
    ('Setup interview', ('refinery-init/references/interview-guide.md',), 950,
     'Clarifying interview answers and configuring gate evidence'),
    ('Scanner collisions', ('refinery-init/references/scanner-collisions.md',), 410,
     'Discovery flags scanner collisions or primary node_modules'),
    ('Council', ('refinery-council/SKILL.md',), 940, 'Convening a committee or verifying an edit with an advisor'),
)

CORE_FRONTMATTER_KEYS = frozenset(('name', 'description', 'license', 'compatibility', 'metadata', 'allowed-tools'))
ALLOWLISTED_EXTENSION_KEYS = frozenset(('disable-model-invocation', 'argument-hint'))

STRUCTURAL_LEAK_PATTERNS = (
    re.compile(r'(?:(?i:\b[A-Za-z]:[\\/]Users[\\/][^\\/\s]+)|/Users/(?!\*)[^/\s]+|/home/(?!\*)[^/\s]+)'),
)


def _iter_json_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _iter_json_strings(k)
            yield from _iter_json_strings(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from _iter_json_strings(item)


def _find_decoded_json_leaks(content):
    try:
        parsed = json.loads(content.lstrip('\ufeff'))
    except ValueError:
        return []
    hits = []
    for s in _iter_json_strings(parsed):
        for rx in STRUCTURAL_LEAK_PATTERNS:
            m = rx.search(s)
            if m:
                hits.append(m.group(0))
    return hits


def parse_frontmatter(path):
    with open(path, encoding='utf-8') as f:
        text = f.read()
    m = re.match(r'^---\n(.*?)\n---\n(.*)$', text, re.S)
    if not m:
        raise AssertionError(f'Missing YAML frontmatter in {path}')
    raw_fm, body = m.group(1), m.group(2)
    fm = {}
    for line in raw_fm.splitlines():
        if not line.strip() or line.strip().startswith('#'):
            continue
        k, v = line.split(':', 1)
        fm[k.strip()] = v.strip().strip('"').strip("'")
    return fm, body, text


MARKDOWN_INLINE_LINK = re.compile(
    r'(?<!\\)\[([^\]\n]*)\]\([ \t]*(<[^>\n]*>|(?:[^\s()]|\([^()\n]*\))*)'
    r'''(?:[ \t]+(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\)))?[ \t]*\)'''
)
MARKDOWN_REFERENCE_LINK = re.compile(r'^[ \t]{0,3}\[[^\]]+\]:[ \t]*(<[^>\n]+>|\S+)')


def markdown_lines(path):
    text = path.read_text(encoding='utf-8')
    if text.startswith('---\n'):
        _, _, text = text.split('---\n', 2)
    fence = ''
    for line in text.splitlines():
        marker = re.match(r'^[ ]{0,3}(`{3,}|~{3,})(.*)$', line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ''
        elif marker:
            fence = marker[1]
        else:
            yield line


def skill_markdown():
    skills = Path(SKILLS_DIR)
    for entry in sorted(skills.glob('*/SKILL.md')):
        yield entry
        yield from sorted((entry.parent / 'references').rglob('*.md'))


class TestPackagingAndTriggers(unittest.TestCase):
    def sample_family_lookup(self, roster):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        use_roster(self, tmp.name, roster)
        return load_roster_module().model_family

    def test_agentskills_frontmatter_core_vs_extensions_and_caps(self):
        with open(os.path.join(REPO_ROOT, 'LICENSE'), 'rb') as f:
            root_license = f.read()

        discovered = sorted(
            d for d in os.listdir(SKILLS_DIR)
            if os.path.isdir(os.path.join(SKILLS_DIR, d))
        )
        self.assertEqual(discovered, ['refinery', 'refinery-council', 'refinery-init'])

        explicit_only_skills = {'refinery-init', 'refinery'}
        for skill_name in discovered:
            sdir = os.path.join(SKILLS_DIR, skill_name)
            skill_md = os.path.join(sdir, 'SKILL.md')
            self.assertTrue(os.path.isfile(skill_md))
            # Bundled LICENSE for standalone npx skills add must be byte-identical to root LICENSE
            lic_path = os.path.join(sdir, 'LICENSE')
            self.assertTrue(os.path.isfile(lic_path))
            with open(lic_path, 'rb') as f:
                self.assertEqual(f.read(), root_license, f'LICENSE byte mismatch in {skill_name}')

            fm, body, full = parse_frontmatter(skill_md)
            self.assertEqual(fm.get('name'), skill_name)
            self.assertEqual(fm.get('license'), 'MIT')

            # Validate core vs allowlisted extension keys separately
            keys = set(fm.keys())
            extensions_used = keys - CORE_FRONTMATTER_KEYS
            self.assertTrue(extensions_used <= ALLOWLISTED_EXTENSION_KEYS, f'unexpected frontmatter keys in {skill_name}: {extensions_used}')
            self.assertNotIn('user-invocable', keys)

            # Tier 1 description: 3rd person, concise (<= 60 words / ~80 tokens)
            desc = fm.get('description', '')
            self.assertLessEqual(len(desc.split()), 60)
            self.assertFalse(desc.lower().startswith(('you ', 'i ', 'we ')))

            # Tier 2 body <= 500 lines and starts with NEVER block near top
            lines = full.splitlines()
            self.assertLessEqual(len(lines), 500)
            never_idx = next((i for i, l in enumerate(lines) if '## Hard Invariants (NEVER)' in l), None)
            self.assertIsNotNone(never_idx, f'Missing NEVER block in {skill_name}')
            self.assertLess(never_idx, 25)

            # Codex agents/openai.yaml policy without display_name
            oai_path = os.path.join(sdir, 'agents', 'openai.yaml')
            self.assertTrue(os.path.isfile(oai_path))
            with open(oai_path, encoding='utf-8') as f:
                oai = f.read()
            self.assertNotIn('display_name', oai)

            if skill_name in explicit_only_skills:
                self.assertEqual(extensions_used, ALLOWLISTED_EXTENSION_KEYS)
                self.assertEqual(fm.get('disable-model-invocation'), 'true')
                self.assertIn('Invoke explicitly', desc)
                self.assertIn('allow_implicit_invocation: false', oai)
            else:
                # Narrow-implicit council skill: explicit exclusions + positive allow_implicit_invocation
                self.assertNotIn('disable-model-invocation', keys)
                self.assertIn('allow_implicit_invocation: true', oai)
                for exclusion in ('quick opinions', 'read-only reviews', 'agent-sent briefs', '/refinery'):
                    self.assertIn(exclusion, desc, f'Missing negative boundary {exclusion!r} in {skill_name} description')

        # Bundled generic sample roster inside refinery/assets/ (roster schema_version: 2)
        roster_path = os.path.join(SKILLS_DIR, 'refinery', 'assets', 'sample-roster.json')
        self.assertTrue(os.path.isfile(roster_path))
        with open(roster_path, encoding='utf-8') as f:
            roster = json.load(f)
        self.assertEqual(roster.get('schema_version'), 2)
        self.assertNotIn('quota_priority', roster)
        self.assertEqual(len(roster['families']), 2)

        model_family = self.sample_family_lookup(roster)

        shapes = {
            't3-code': ({'providerInstanceId', 'model', 'options'}, 'model', 'options'),
            'paseo': ({'provider', 'settings'}, 'provider', 'settings'),
        }
        for host, (keys, id_key, opt_key) in shapes.items():
            roles = roster['harnesses'][host]['roles']
            self.assertFalse({'worker', 'worker_alt', 'reviewer', 'reviewer_alt'} & set(roles), host)
            workers, reviewers = roles['workers'], roles['reviewers']
            self.assertTrue(isinstance(workers, list) and workers, f'{host}: empty workers')
            self.assertTrue(isinstance(reviewers, list) and reviewers, f'{host}: empty reviewers')
            all_entries = workers + reviewers + [roles[k] for k in ('integrator', 'research') if k in roles]
            for entry in all_entries:
                self.assertEqual(set(entry.keys()), keys, f'{host}: unexpected entry keys {entry}')
                self.assertIsInstance(entry[opt_key], dict, f'{host}: {opt_key} must be a dict in {entry}')
                self.assertNotEqual(model_family(entry[id_key]), 'unknown', f'{host}: unrecognized model family in {entry}')
            w_fam = model_family(workers[0][id_key])
            self.assertTrue(
                any(model_family(r[id_key]) not in (w_fam, 'unknown') for r in reviewers),
                f'{host}: no cross-family reviewer for primary worker {workers[0]}',
            )

    def test_refinery_council_guardrails_and_markdown_only_packaging(self):
        cdir = os.path.join(SKILLS_DIR, 'refinery-council')
        # Markdown-only standalone skill: exact 3-file package (no scripts, references, or stray files)
        rel_files = sorted(
            os.path.relpath(os.path.join(r, fn), cdir).replace('\\', '/')
            for r, _, fns in os.walk(cdir)
            for fn in fns
        )
        self.assertEqual(rel_files, ['LICENSE', 'SKILL.md', 'agents/openai.yaml'])

        with open(os.path.join(cdir, 'SKILL.md'), encoding='utf-8') as f:
            council_md = f.read()
        self.assertLessEqual(len(council_md.splitlines()), 60)
        for tok in (
            'Child role guard',
            'Not inside `/refinery`',
            'same-family',
            'family unverified',
            '`families` table',
            'orchestrator_capabilities',
            'roles.reviewers',
            'providerInstanceId',
            'settings',
            'fork_turns: "none"',
            'subagent_type: "fork"',
            't3_thread_send',
            'mode: "async"',
            'isolation: "shared"',
            'isolation: "worktree"',
            'Workspace: "inherit"',
            'git status --porcelain --untracked-files=all',
            'git diff HEAD',
            'no delegation tool',
            'You are a read-only, non-delegating participant; do not edit files, spawn subagents, and never load refinery-council.',
        ):
            self.assertIn(tok, council_md, f'Missing guardrail token in refinery-council/SKILL.md: {tok!r}')

        # Refinery Hard Invariants (NEVER) block must explicitly forbid invoking refinery-council mid-run
        with open(os.path.join(SKILLS_DIR, 'refinery', 'SKILL.md'), encoding='utf-8') as f:
            ref_md = f.read()
        never_section = ref_md.split('## Hard Invariants (NEVER)', 1)[1].split('## 1.', 1)[0]
        self.assertIn('refinery-council', never_section)

    def test_t3_zero_hop_inline_invariants_present(self):
        skill_md = os.path.join(SKILLS_DIR, 'refinery', 'SKILL.md')
        with open(skill_md, encoding='utf-8') as f:
            text = f.read()
        required_snippets = (
            'orchestrator_capabilities',
            'omittedModels',
            'canRunChildTask',
            'T3_ACP_MCP_CALL',
            'NEVER match `delegate_task` alone',
            '`workers`',
            '`reviewers`',
            'target.options',
            '`delegate_task` takes no `cwd`',
            'mode: "async"',
            'isolation: "shared"',
            'task_cancel(taskId)',
            't3_thread_read',
            't3_thread_send',
            'fresh `delegate_task`',
            'server restart',
            'isolation: "worktree"',
            'Child role guard',
            'Other / Ambiguous',
        )
        for snip in required_snippets:
            self.assertIn(snip, text, f'Missing 0-hop T3 invariant in refinery/SKILL.md: {snip}')
        t3_rules = text.split('## 2. T3 Code rules', 1)[1].split('## 3.', 1)[0]
        for snip in (
            'In cross-family runs, `reviewers` holds checked models from ≥2 families and `unknown` never qualifies',
            'In cross-family runs, choose the first available known-family `workers` entry leaving an eligible reviewer',
            "in `SUBMITTED`, the first available `reviewers` entry whose family differs from every writer's",
            'Mark unmapped ids ineligible for cross-family runs',
        ):
            self.assertIn(snip, t3_rules)

    def test_docs_state_first_use_corrections(self):
        skills = Path(SKILLS_DIR)
        expected = {
            'refinery/SKILL.md': (
                'Keep input files outside the checkout or in a folder Git ignores in the primary checkout.',
            ),
            'refinery-init/SKILL.md': (
                'Never write personal absolute paths, private model slugs, or subscription settings into `.refinery/`',
                'The scripts check only home-directory paths and only in `team` mode.',
            ),
            'refinery-init/references/interview-guide.md': (
                'with a runner in an existing environment or saved runner output',
                'a cold run with tests registered (must pass with a positive count)',
                'a run with no tests registered (must fail)',
                'If the runner supports skipping, check an all-skipped run.',
                'If it passes, tell the user the pattern counts skipped tests.',
                'Report each unconfirmed case to the user.',
                'tell the owner the counted unit and that the pattern cannot see skips within groups',
            ),
            'refinery/references/escalation.md': (
                'For delegations without a change, record task name, model and result file path before dispatch and handle afterward',
                'via `flow.py rule TEXT` without `--change`',
                "use the roster's `research` entry if present or ask the owner",
                'on restart collect the result first and redispatch only after confirmed end',
            ),
            'refinery-init/assets/profile.md.tmpl': (
                'a passing receipt keyed by the candidate tree, trusted config and gate command',
                'gates that tree once if no receipt matches',
            ),
        }
        for filename, phrases in expected.items():
            with self.subTest(filename=filename):
                text = (skills / filename).read_text(encoding='utf-8')
                for phrase in phrases:
                    self.assertIn(phrase, text)

    def test_reading_path_word_limits(self):
        skills = Path(SKILLS_DIR)
        for name, files, limit, reason in READING_PATHS:
            with self.subTest(path=name, reason=reason):
                words = sum(len((skills / file).read_text(encoding='utf-8').split()) for file in files)
                self.assertLessEqual(words, limit, f'{name} has {words} words (at most {limit})')

    def test_reading_paths_cover_all_skill_docs_and_link_references(self):
        skills = Path(SKILLS_DIR)
        listed = {skills / file for _, files, _, _ in READING_PATHS for file in files}
        self.assertEqual(listed, set(skill_markdown()))

        for entry in sorted(skills.glob('*/SKILL.md')):
            targets = set()
            for line in markdown_lines(entry):
                line = re.sub(r'(`+).*?\1', '', line)
                for match in MARKDOWN_INLINE_LINK.finditer(line):
                    url = urlsplit(match[2].removeprefix('<').removesuffix('>'))
                    if not (url.scheme or url.netloc or url.path.startswith('/')):
                        targets.add((entry.parent / unquote(url.path)).resolve())
            for reference in (entry.parent / 'references').rglob('*.md'):
                with self.subTest(skill=entry.parent.name, reference=reference.relative_to(entry.parent)):
                    self.assertIn(reference.resolve(), targets)

    def test_refinery_entry_frontmatter_description(self):
        # The frontmatter keeps its name, and the description keeps what it triggers on without the retired Lead label.
        fm, _, _ = parse_frontmatter(os.path.join(SKILLS_DIR, 'refinery', 'SKILL.md'))
        self.assertEqual(fm.get('name'), 'refinery')
        desc = fm.get('description', '')
        for phrase in ("a repository's .refinery/", 'worktree slots', 'independent review', 'isolated gates', 'T3 Code', 'Paseo',
                       'Claude Code', 'Codex CLI', 'Antigravity', 'Invoke explicitly to run refinery orchestration.'):
            self.assertIn(phrase, desc)
        self.assertNotIn('zero' + '-edit', desc.lower())

    def test_documents_name_no_removed_tool(self):
        # Built from pieces so that this file, which is checked too, never holds the names themselves.
        removed = ['run_' + 'metrics', 'slots.py ' + 'status', 'lead_fast' + '_path', 'no_fast' + '_path_globs', 'zero' + '-edit',
                   'fast' + ' path', 'fast' + '-path', 'cp.py <state> ' + 'add', 'cp.py <state> ' + 'archive',
                   'cp.py <state> ' + 'detail', 'cp.py ' + 'set', 'cp.py <state> ' + 'set', 'cp.py "<state>" ' + 'set',
                   '--wave' + '-ticket', 'generated' + '_globs', 'rework-past' + '-cap', 'hand-driven' + ' wave',
                   'wave' + ' integrator', 'staging' + '_slot', 'staging' + ' slot', '`stag' + 'ing`']
        refs = os.path.join(SKILLS_DIR, 'refinery', 'references')
        init_dir = os.path.join(SKILLS_DIR, 'refinery-init')
        paths = [os.path.join(SKILLS_DIR, 'refinery', 'SKILL.md'), os.path.join(SKILLS_DIR, 'refinery', 'agents', 'openai.yaml'),
                 os.path.join(init_dir, 'SKILL.md'), os.path.join(init_dir, 'agents', 'openai.yaml'),
                 os.path.join(SKILLS_DIR, 'refinery-council', 'SKILL.md'), os.path.join(REPO_ROOT, 'README.md'),
                 os.path.join(REPO_ROOT, 'SECURITY.md'), os.path.abspath(__file__)]
        paths += [os.path.join(r, fn) for r, _, fns in os.walk(refs) for fn in fns]
        paths += [os.path.join(r, fn) for sub in ('references', 'assets') for r, _, fns in os.walk(os.path.join(init_dir, sub)) for fn in fns]
        self.assertGreaterEqual(len(paths), 13)
        for path in paths:
            with open(path, encoding='utf-8') as f:
                text = f.read().lower()
            for name in removed:
                self.assertFalse(name in text, f'{os.path.relpath(path, REPO_ROOT)} names the removed {name!r}')

    def test_readme_when_to_use_section(self):
        lines = Path(REPO_ROOT, 'README.md').read_text(encoding='utf-8').splitlines()
        heading = '## When to Use'
        self.assertEqual(lines.count(heading), 1)
        start = lines.index(heading)
        intro = '\n'.join(lines[:start]).strip()
        self.assertEqual(len(intro.split('\n\n')), 2, 'expected the title and one opening paragraph')
        end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith('## ')), len(lines))
        self.assertEqual(lines[end:end + 1], ['## Prerequisites'])
        section = '\n'.join(lines[start:end])
        self.assertLessEqual(len(section.split()), 170)
        self.assertNotRegex(section, '[\u2018\u2019\u201c\u201d]')

    def test_changelog_headings_are_dated(self):
        with open(os.path.join(REPO_ROOT, 'CHANGELOG.md'), encoding='utf-8') as f:
            headings = [line for line in f.read().splitlines() if line.startswith('## [')]
        if headings[:1] == ['## [Unreleased]']:
            headings = headings[1:]
        self.assertGreaterEqual(len(headings), 6, 'CHANGELOG.md needs at least six release headings')
        self.assertEqual(headings[:6], [
            '## [0.2.0] - 2026-12-10',
            '## [0.1.1] - 2026-12-09',
            '## [0.1.0] - 2026-12-09',
            '## [0.0.1] - 2026-12-08',
            '## [4.0.1] - 2026-12-07',
            '## [4.0.0] - 2026-12-07',
        ])
        for heading in headings:
            m = re.fullmatch(r'## \[\d+\.\d+\.\d+\] - (\d{4}-\d{2}-\d{2})', heading)
            self.assertIsNotNone(m, f'release heading without a date in the form "## [x.y.z] - YYYY-MM-DD": {heading!r}')
            try:
                datetime.date.fromisoformat(m.group(1))
            except ValueError:
                self.fail(f'release heading with an impossible date: {heading!r}')

    def test_changelog_has_4_0_0_upgrade_notes(self):
        heading = '## [4.0.0] - 2026-12-07'
        title = '### Upgrading from 3.0.x'
        lines = Path(REPO_ROOT, 'CHANGELOG.md').read_text(encoding='utf-8').splitlines()
        self.assertIn(heading, lines, f'CHANGELOG.md has no heading "{heading}"')
        start = lines.index(heading) + 1
        end = next(
            (i for i in range(start, len(lines)) if lines[i].startswith(('- ', '## '))),
            len(lines),
        )
        self.assertTrue(end < len(lines) and lines[end].startswith('- '), '4.0.0 needs a changelog entry')
        notes = lines[start:end]
        first = next((line for line in notes if line.strip()), '')
        self.assertEqual(first, title, f'the 4.0.0 section must start with {title}')
        words = len(' '.join(notes).split())
        self.assertLessEqual(words, 220, f'{title} has {words} words (at most 220)')

        link = 'CHANGELOG.md#upgrading-from-30x'
        readme = Path(REPO_ROOT, 'README.md').read_text(encoding='utf-8')
        pointers = [line for line in readme.splitlines() if f'({link})' in line]
        self.assertEqual(len(pointers), 1, f'README.md needs exactly one line that links {link}')

    def test_changelog_has_upgrade_notes(self):
        title = 'Upgrading from 2.0.x'
        heading = '## [3.0.0] - 2026-12-06'
        with open(os.path.join(REPO_ROOT, 'CHANGELOG.md'), encoding='utf-8') as f:
            lines = f.read().splitlines()
        self.assertTrue(heading in lines, f'CHANGELOG.md has no heading "{heading}"')
        start = lines.index(heading) + 1
        end = next((i for i in range(start, len(lines)) if lines[i].startswith('## ')), len(lines))
        section = lines[start:end]
        subs = [i for i, line in enumerate(section) if line.startswith('### ')]
        # Directly under the 3.0.0 heading (only blank lines between), followed by ### Added, ### Changed and ### Removed.
        self.assertEqual(
            [section[i] for i in subs],
            [f'### {title}', '### Added', '### Changed', '### Removed'],
            f'the 3.0.0 section needs ### {title}, ### Added, ### Changed and ### Removed in order',
        )
        self.assertFalse(any(line.strip() for line in section[:subs[0]]), f'text stands between the 3.0.0 heading and ### {title}')
        # Word budget, counted as whitespace-separated words from the subsection heading up to ### Added.
        words = len(' '.join(section[subs[0]:subs[1]]).split())
        self.assertLessEqual(words, 220, f'### {title} has {words} words (at most 220)')

        # README.md points to the subsection in one sentence, by the anchor GitHub derives from its heading.
        anchor = re.sub(r'[^a-z0-9 _-]', '', title.lower()).replace(' ', '-')
        with open(os.path.join(REPO_ROOT, 'README.md'), encoding='utf-8') as f:
            pointers = [line for line in f.read().splitlines() if f'(CHANGELOG.md#{anchor})' in line]
        self.assertEqual(len(pointers), 1, f'README.md needs exactly one line that links CHANGELOG.md#{anchor}')

    def test_standalone_single_skill_copy_isolation(self):
        """Installing either skill alone via `npx skills add --copy` must run with zero cross-skill imports."""
        tmp = tempfile.mkdtemp(prefix='refinery-standalone-')
        self.addCleanup(lambda: _rmtree_force(tmp))

        # 1. Isolated refinery-init copy
        init_copy = os.path.join(tmp, 'only-init')
        shutil.copytree(os.path.join(SKILLS_DIR, 'refinery-init'), init_copy)
        repo = os.path.join(tmp, 'sample-repo')
        os.makedirs(repo)
        subprocess.run(['git', '-C', repo, 'init', '-b', 'main'], check=True, capture_output=True)
        subprocess.run(['git', '-C', repo, 'config', 'user.email', 't@example.com'], check=True, capture_output=True)
        subprocess.run(['git', '-C', repo, 'config', 'user.name', 'Tester'], check=True, capture_output=True)
        with open(os.path.join(repo, 'a.py'), 'w', encoding='utf-8') as f:
            f.write('x = 1\n')
        subprocess.run(['git', '-C', repo, 'add', '-A'], check=True, capture_output=True)
        subprocess.run(['git', '-C', repo, 'commit', '-m', 'init'], check=True, capture_output=True)

        r = subprocess.run(
            [sys.executable, '-B', '-W', 'error', os.path.join(init_copy, 'scripts', 'discover.py'), '--repo', repo, '--json'],
            capture_output=True, text=True, encoding='utf-8',
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('"git_ok": true', r.stdout)

        # 2. Isolated refinery copy
        ref_copy = os.path.join(tmp, 'only-refinery')
        shutil.copytree(os.path.join(SKILLS_DIR, 'refinery'), ref_copy)
        cp_tmp = os.path.join(tmp, 'cp-state')
        os.makedirs(cp_tmp)
        r2 = subprocess.run(
            [sys.executable, '-B', '-W', 'error', os.path.join(ref_copy, 'scripts', 'cp.py'), cp_tmp, 'init'],
            capture_output=True, text=True, encoding='utf-8',
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)

        # 3. Isolated refinery-council copy (Markdown-only, self-contained)
        council_copy = os.path.join(tmp, 'only-council')
        shutil.copytree(os.path.join(SKILLS_DIR, 'refinery-council'), council_copy)
        fm, _, _ = parse_frontmatter(os.path.join(council_copy, 'SKILL.md'))
        self.assertEqual(fm.get('name'), 'refinery-council')
        self.assertTrue(os.path.isfile(os.path.join(council_copy, 'LICENSE')))
        self.assertTrue(os.path.isfile(os.path.join(council_copy, 'agents', 'openai.yaml')))

    def test_zero_personal_leakage_and_optional_external_denylist(self):
        external_tokens = []
        deny_file = os.environ.get('REFINERY_LEAK_DENYLIST_FILE')
        if deny_file and os.path.isfile(deny_file):
            with open(deny_file, encoding='utf-8') as f:
                external_tokens = [l.strip() for l in f if l.strip() and not l.strip().startswith('#')]

        for root, dirs, files in os.walk(REPO_ROOT):
            dirs[:] = [d for d in dirs if d not in ('.git', '__pycache__', '.pytest_cache')]
            for fn in files:
                fpath = os.path.join(root, fn)
                rel = os.path.relpath(fpath, REPO_ROOT).replace('\\', '/')
                if rel == 'tests/test_packaging_and_triggers.py':
                    continue
                with open(fpath, encoding='utf-8', errors='replace') as f:
                    content = f.read()
                for lineno, line in enumerate(content.splitlines(), 1):
                    if 'HOME_PATH_RE' in line:
                        continue
                    for rx in STRUCTURAL_LEAK_PATTERNS:
                        m = rx.search(line)
                        self.assertIsNone(m, f'Structural path leak in {rel}:{lineno}: {m.group(0) if m else ""}')
                if fn.endswith('.json'):
                    hits = _find_decoded_json_leaks(content)
                    self.assertEqual(hits, [], f'Decoded JSON path leak in {rel}: {hits}')
                for tok in external_tokens:
                    self.assertNotIn(tok.lower(), content.lower(), f'External denylist token leaked in {rel}')

        # Verify scanner catches BOM JSON escaped newlines, quoted MSVC flags, bold Markdown, and mount paths
        raw_json = '\ufeff{"gate_cmd":"echo ready\\n/' + 'home/' + 'alice/bin/test"}'
        self.assertTrue(_find_decoded_json_leaks(raw_json), 'BOM escaped-newline JSON missed')
        for sample in (
            'clang -I/' + 'home/' + 'alice',
            'clang-cl /I/' + 'home/' + 'alice/include /c main.cpp',
            'clang-cl /I C:\\' + 'Users\\' + 'alice\\include /c main.cpp',
            'Use **/' + 'home/' + 'alice/sdk** for local builds.',
            '/mnt/c/' + 'Users/' + 'alice',
        ):
            self.assertTrue(any(rx.search(sample) for rx in STRUCTURAL_LEAK_PATTERNS), f'leak scanner missed {sample!r}')

        # Verify release docs present
        self.assertTrue(os.path.isfile(os.path.join(REPO_ROOT, 'SECURITY.md')))
        self.assertTrue(os.path.isfile(os.path.join(REPO_ROOT, 'CHANGELOG.md')))

    def test_trigger_baseline_and_five_host_eval_matrix(self):
        # Verify README documents skills-ref extension behavior and all 5 hosts + wf-1 near-miss baseline
        with open(os.path.join(REPO_ROOT, 'README.md'), encoding='utf-8') as f:
            readme = f.read()
        for required in ('skills-ref', 'T3 Code', 'Paseo', 'Claude Code', 'Codex CLI', 'Antigravity', 'wf-1', 'Manual 5-Host Evaluation Matrix'):
            self.assertIn(required, readme)

        # Verify worker-envelope template carries Child Role Guard & Step 1 git-write probe
        with open(os.path.join(SKILLS_DIR, 'refinery-init', 'assets', 'worker-envelope.md.tmpl'), encoding='utf-8') as f:
            env_tmpl = f.read()
        self.assertIn('Child role guard', env_tmpl)
        self.assertIn('Git-write preflight', env_tmpl)
        self.assertTrue(env_tmpl.endswith('## Required Answer\nAnswer in the form the writer brief gives.\n'))

        # Verify all 5 adapter files exist and contain verified host signatures
        adapters_dir = os.path.join(SKILLS_DIR, 'refinery', 'references', 'adapters')
        expected_adapter_terms = {
            't3-code.md': ('orchestrator_capabilities',),
            'paseo.md': ('create_agent', 'get_agent_status', 'cancel_agent', 'daemon.mcp.injectIntoAgents', 'notifyOnFinish'),
            'claude-code.md': ('subagent_type: "Plan"', 'isolation: "worktree"'),
            'codex-cli.md': ('spawn_agent', 'fork_turns: "none"', 'git rev-parse --git-dir'),
            'antigravity.md': ('invoke_subagent', 'Workspace: "inherit"', 'manage_subagents'),
        }
        for fn, terms in expected_adapter_terms.items():
            ap = os.path.join(adapters_dir, fn)
            self.assertTrue(os.path.isfile(ap), f'missing adapter {fn}')
            with open(ap, encoding='utf-8') as f:
                txt = f.read()
            for term in terms:
                self.assertIn(term, txt, f'adapter {fn} missing {term!r}')

    def test_documents_state_structure_and_records(self):
        with open(os.path.join(SKILLS_DIR, 'refinery', 'SKILL.md'), encoding='utf-8') as f:
            skill_md = f.read()
        with open(os.path.join(SKILLS_DIR, 'refinery', 'references', 'contract.md'), encoding='utf-8') as f:
            contract_md = f.read().lower()

        self.assertNotIn('sha-pinned', skill_md.lower())
        self.assertIn('first `submit`', skill_md.lower())
        for phrase in (
            'mode b',
            'mode a',
            'flow.py plan',
            'without owner decision',
            'cover the goal and invariants',
            'base already breaks',
            'parallel changes must fit',
            'command boundary',
            'mode=a: <reason>',
            'repairs <change>: <item clause>',
            "latest plan's `change`, `goal`, `scope`, `invariants`, `requirements`, `sources`",
            'each `start` criterion (`id`/`by`/`text`)',
            'to add criteria or change `tests`,',
            'return json `{change,criteria,tests}` (added criteria, full tests)',
            'in `building`',
        ):
            self.assertIn(phrase, contract_md, f'Missing structure/records rule in contract.md: {phrase!r}')

        close_section = skill_md.split('## 5. Close', 1)[1].lower()
        self.assertIn('decision lines', close_section)
        self.assertIn('as risks', close_section)
        self.assertIn('never as owner time', close_section)

    def test_review_doc_says_where_the_verdict_file_comes_from(self):
        text = (Path(SKILLS_DIR) / 'refinery' / 'references' / 'review.md').read_text(encoding='utf-8')
        section = text.split('## 2. Answers, findings and rulings', 1)[1].split('## 3.', 1)[0]
        for sentence in ('The brief names a verdict file when one can be prepared.',
                         'The reviewer writes the JSON there or answers with it.',
                         'The Lead passes a file holding it to `verdict --file`.'):
            self.assertIn(sentence, section)

    def test_documents_state_review_method(self):
        with open(os.path.join(SKILLS_DIR, 'refinery', 'SKILL.md'), encoding='utf-8') as f:
            skill_md = f.read()
        with open(os.path.join(SKILLS_DIR, 'refinery', 'references', 'review.md'), encoding='utf-8') as f:
            review_md = f.read()
        with open(os.path.join(SKILLS_DIR, 'refinery-init', 'assets', 'review-checklist.md.tmpl'), encoding='utf-8') as f:
            checklist = f.read()

        sec1 = review_md.split('## 1. Blocking standard', 1)[1].split('## 2.', 1)[0].lower()
        self.assertIn('review brief', sec1)

        rev_low = review_md.lower()
        for phrase in (
            'concerns',
            'coverage gap',
            '--rule',
            '--dismiss',
            'fresh read-only',
            'every writer family',
        ):
            self.assertIn(phrase, rev_low, f'review.md missing {phrase!r}')

        skill_low = skill_md.lower()
        self.assertIn('wrong outcome', sec1)
        self.assertIn('base commit does not already give', sec1)
        self.assertIn('defect the base already has is a note', sec1)

        close_section = skill_md.split('## 5. Close', 1)[1].lower()
        self.assertIn('flow.py report', close_section)
        self.assertIn('rulings', close_section)
        self.assertIn('dismissals', close_section)

        self.assertNotIn('.refinery/review-checklist.md', rev_low)
        self.assertNotIn('brief, checklist', skill_low)
        chk_low = checklist.lower()
        for phrase in (
            'review brief',
            'criterion or invariant',
            '**interfaces**',
            '**test integrity**',
            '**scope**',
            '${stack_checklist_items}',
        ):
            self.assertIn(phrase, chk_low, f'review-checklist.md.tmpl missing {phrase!r}')
        for phrase in (
            'wrong outcome',
            'base commit does not already give',
            'owned_paths',
        ):
            self.assertNotIn(phrase, chk_low, f'review-checklist.md.tmpl still contains {phrase!r}')

    def test_documents_state_allocation_and_limits(self):
        references = Path(SKILLS_DIR) / 'refinery' / 'references'
        esc = (references / 'escalation.md').read_text(encoding='utf-8').lower()
        skill = (references.parent / 'SKILL.md').read_text(encoding='utf-8').lower()
        invariants = skill.split('## hard invariants (never)', 1)[1].split('## 1.', 1)[0]
        sections = {
            'stop': esc.split('## 1.', 1)[1].split('## 2.', 1)[0],
            'allocation': esc.split('## 3.', 1)[1].split('## 4.', 1)[0],
            'restart': esc.split('## 4.', 1)[1].split('## 5.', 1)[0],
            'states': skill.split('## 4. the loop', 1)[1].split('## 5.', 1)[0],
            'review modes': invariants,
            'run start': skill.split('## 3.', 1)[1].split('## 4.', 1)[0],
        }
        phrases = {
            'stop': (
                'a second review that does not approve stops the change unless it',
                'leaves fewer ids open',
                'on any host, run `flow.py stop c --reason text`',
                'or no eligible reviewer',
                'known-family roster reviewer',
                'independent of every writer family',
                'cross-family runs need',
                '[allocation](#3-allocation-and-limits)',
                'await temporarily unavailable eligible reviewers',
                'recorded `start`, `fix` or `review`',
                'when its model cannot run, [outage.md](outage.md) gives the round to another model under a new record',
                'never dispatch another model',
                '[re-plan after any stop](../skill.md#4-the-loop)',
                '`plan` refuses the stopped id',
                'without creating a successor',
                "target's new head after land conflicts",
            ),
            'allocation': (
                'fixes the mode for the run',
                'exactly one label, even with an empty member list',
                'the exact recorded `one-family` or `cross-family` value governs',
                'an absent or other value means cross-family',
                '**cross-family allocation**: stop if the host has only one configured family',
                'exclude unmapped models',
                'roster priority',
                'leaving an eligible reviewer',
                'use checked reviewers in both modes',
                'at least two reviewer families',
                'cross-family review',
                'in `submitted`, take the first available [eligible reviewer](#1-what-stops-a-change) from `reviewers`',
                "first roster reviewer for this host whose model differs from every writer model",
                'await that reviewer if temporarily unavailable',
                'in `reviewing`, recover, await or retry the recorded review and model',
                'draft from the stopped contract',
                'without partial code',
                'for the next writer in roster order',
                'before recording `fix`',
                'next available same-family writer in roster order',
                'in a cross-family run another family requires a reviewer independent of both writer families',
                'wait if neither is available',
                'other of two families reviews',
                'keep the recorded `fix` model',
                '`--self` writer never switches',
                'hands over to a new session',
                'run_start',
                'usage limits or provider errors',
                'retry once available',
            ),
            'restart': (
                'before redispatch',
                "check the writer lease's slot",
                'submit a finished commit under its record instead',
                'recover and record finished verdicts',
                'retain leases and await confirmed end or cancellation',
                'dispatch under the same record and model',
            ),
            'states': (
                'after any stop, re-plan under a new id',
            ),
            'review modes': (
                'one-family runs are supported',
                'state the mode at `run_start` and close',
                'family_independent=false',
                'fresh read-only subagent',
                'never the lead or a writer of the change',
            ),
            'run start': (
                'full hosts run one-family with a usable one-label `families` table, cross-family otherwise',
                'degraded hosts always run one-family',
            ),
        }
        for section, rules in phrases.items():
            for phrase in rules:
                self.assertIn(phrase, sections[section], f'{section} missing {phrase!r}')
        self.assertNotIn('cannot run or be awaited', sections['stop'])

        adapters_dir = os.path.join(SKILLS_DIR, 'refinery', 'references', 'adapters')
        for fn in ('t3-code.md', 'paseo.md', 'claude-code.md', 'codex-cli.md', 'antigravity.md'):
            with open(os.path.join(adapters_dir, fn), encoding='utf-8') as f:
                txt = f.read()
            self.assertNotIn('.refinery/review-checklist.md', txt)
            self.assertNotIn('author_family != reviewer_family', txt, f'adapter {fn} must not restate the family rule')
            if fn in ('t3-code.md', 'paseo.md'):
                self.assertIn('one-family review', txt)
            else:
                self.assertIn('[escalation.md §4](../escalation.md#4-restart)', txt)

        roster_path = os.path.join(SKILLS_DIR, 'refinery', 'assets', 'sample-roster.json')
        with open(roster_path, encoding='utf-8') as f:
            roster = json.load(f)
        model_family = self.sample_family_lookup(roster)

        id_keys = {'t3-code': 'model', 'paseo': 'provider'}
        for host, id_key in id_keys.items():
            roles = roster['harnesses'][host]['roles']
            rev_fams = {model_family(r[id_key]) for r in roles['reviewers']}
            self.assertNotIn('unknown', rev_fams, f'{host}: unknown reviewer family')
            self.assertGreaterEqual(len(rev_fams), 2, f'{host}: reviewers must hold at least two families')
            for worker in roles['workers']:
                wfam = model_family(worker[id_key])
                self.assertNotEqual(wfam, 'unknown', f'{host}: unknown worker family in {worker}')
                self.assertTrue(
                    any(rf != wfam for rf in rev_fams),
                    f'{host}: worker {worker} has no reviewer of another family',
                )
        self.assertIn('at least two families', roster.get('comment', '').lower())
        self.assertIn('for a cross-family run', roster['comment'].lower())

        with open(os.path.join(REPO_ROOT, 'README.md'), encoding='utf-8') as f:
            readme = f.read()
        roster_sec = readme.split('### Personal Model Roster', 1)[1].split('## Three-Layer Ownership', 1)[0].lower()
        self.assertIn('reviews have been checked', roster_sec)
        self.assertIn('at least two families', roster_sec)
        self.assertIn('every writer', roster_sec)
        self.assertNotIn('inherits `workers` if omitted', roster_sec)


    def test_references_state_contract_review_and_resume_rules(self):
        refinery = Path(SKILLS_DIR) / 'refinery'
        references = refinery / 'references'
        phrases = {
            'contract.md': (
                "the goal states the change's decisions",
                'other top-level key is refused',
                'may be an empty list',
            ),
            'review.md': (
                'every review round requires a known reviewer family differing from every writer family',
                'unasked ids are refused',
                'for `fix --self`, read the printed contract, slot path, fix lines and any absolute source paths',
                'the lead receives no brief',
                'failed criteria with evidence and rulings, and blocking findings',
            ),
            'escalation.md': (
                'before preparing a slot, run `next`, submit finished writer commits',
            ),
        }
        for filename, rules in phrases.items():
            content = (references / filename).read_text(encoding='utf-8').lower()
            for phrase in rules:
                self.assertIn(phrase, content, f'{filename} missing {phrase!r}')

        paseo = (refinery / 'references' / 'adapters' / 'paseo.md').read_text(encoding='utf-8')
        self.assertIn('SKILL.md §2 rules 2 and 3', paseo)
        self.assertIn('whole `provider` wherever T3 Code uses `model`', paseo)
        self.assertIn('SKILL.md §2 rule 4', paseo)
        self.assertIn(
            'use `get_agent_status` only on completion wakeup, for external mcp client inspection, or on resume',
            paseo.lower(),
        )

    def test_refinery_relative_links_resolve(self):
        skills = Path(SKILLS_DIR)

        def heading_anchors(path):
            anchors = set()
            previous = ''
            for line in markdown_lines(path):
                heading = re.match(r'^ {0,3}#{1,6}[ \t]+(.+?)\s*#*\s*$', line)
                if heading or (previous and re.fullmatch(r' {0,3}(?:=+|-+)\s*', line)):
                    title = heading[1] if heading else previous
                    title = MARKDOWN_INLINE_LINK.sub(r'\1', title)
                    slug = ''.join(c for c in title.strip().lower() if c.isalnum() or c in '- ').replace(' ', '-')
                    anchor, suffix = slug, 1
                    while anchor in anchors:
                        anchor = f'{slug}-{suffix}'
                        suffix += 1
                    anchors.add(anchor)
                    previous = ''
                else:
                    previous = line.strip()
            return anchors

        for doc in skill_markdown():
            skill = skills / doc.relative_to(skills).parts[0]
            for line in markdown_lines(doc):
                line = re.sub(r'(`+).*?\1', '', line)
                links = [match[2] for match in MARKDOWN_INLINE_LINK.finditer(line)]
                reference = MARKDOWN_REFERENCE_LINK.match(line)
                if reference:
                    links.append(reference[1])
                for link in links:
                    url = urlsplit(link.removeprefix('<').removesuffix('>'))
                    if url.scheme or url.netloc or url.path.startswith('/'):
                        continue
                    target = doc.parent / unquote(url.path) if url.path else doc
                    with self.subTest(doc=doc.relative_to(skills), link=link):
                        self.assertTrue(target.resolve().is_relative_to(skill), f'cross-skill link to {target}')
                        self.assertTrue(target.is_file(), f'missing file {target}')
                        if url.fragment:
                            self.assertIn(unquote(url.fragment), heading_anchors(target), f'missing heading in {target}')


if __name__ == '__main__':
    unittest.main()
