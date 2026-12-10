# `refinery-kit`

A shareable, harness-agnostic [`agentskills.io`](https://agentskills.io) multi-skill platform for bootstrapping (`refinery-init`) and operating (`refinery`) repository-local multi-agent workflows that carry each change from a fixed contract through independent review and an isolated gate to the target branch — plus a lightweight, zero-ceremony `refinery-council` skill for ad-hoc committee debates and post-edit advisor verification where the Lead edits directly.

## When to Use

- Without `policy`, a `/refinery` change takes at least one writer session, one reviewer session in a fresh context, and one full run of the configured gate command. The Lead session coordinates the work. A fix round adds a second review.
- Use it when a change must be right on a branch others depend on and warrants independent review and a full gate before the target branch. The repository's gate command should run tests that prove the change.
- Skip it for edits you can verify directly, goals still in flux, or repositories whose gate command runs no tests. `start` fixes the contract's goal, scope, and invariants. Changing them requires the owner's approval. The gate requires a positive test count.
- `policy`: low-stakes changes land before review ([adaptive.md](skills/refinery/references/adaptive.md)).
- Use `refinery-council` when the Lead edits directly with a committee debate or an advisor's check after the edit.
- Weigh the added sessions and gate time per task. The kit enforces no token or spending cap.

## Prerequisites

- **Python** ≥ 3.10 (standard library only; zero pip dependencies)
- **Git** ≥ 2.38 (`git merge-tree --write-tree` for deterministic wave merge verification)

## Included Skills (`npx skills add` Compatible)

Each skill under `skills/` is **100% self-contained** (zero cross-skill imports, bundled MIT `LICENSE`, Python stdlib only):

| Skill | Pattern | Role |
| :--- | :--- | :--- |
| **[`refinery-init`](skills/refinery-init/SKILL.md)** | Inversion + Generator | Auto-discovers repo facts (`discover.py`), runs a ≤7-question interview, previews diffs (`render.py --dry-run`), and renders/safely updates `.refinery/` governance config only (never touches runtime state or worktrees). Explicit-only. |
| **[`refinery`](skills/refinery/SKILL.md)** | Pipeline + Tool Wrapper + Reviewer | Initializes runtime `state/` + manual worktrees (`slots.py init`), carries each change from a fixed contract to the target branch (`flow.py` `plan`, `start`, `submit`, `review`, `verdict`, `fix`, `land`, and with a `policy` `cover` and `release`; `next` and `report` read the ledger), enforces v1 leases & review chains (`cp.py`), runs isolated detached gates (`slots.py gate`), and promotes via old-OID CAS (`slots.py promote`). Explicit-only. |
| **[`refinery-council`](skills/refinery-council/SKILL.md)** | Lightweight Council + Advisor | Markdown-only protocol for ordinary edits where the Lead writes code directly and uses peers for a 1–2 round committee debate or post-edit advisor verification (reads `~/.config/refinery/roster.json` read-only; zero `.refinery/` setup or scripts). Narrow implicit trigger by default. |

## Installation

To try the universal Lead in a disposable project, run `python preview/stage.py <project-directory> --host codex` from the candidate checkout. The other host choices are `claude`, `antigravity`, and `pi`. Staging copies the committed candidate into the project's skills directory as `refinery-next`. Invoke that name explicitly. The first task record identifies the staged skill file and source commit. The preview works in non-Git directories and detects existing repository governance before writing.

```bash
# Install all three skills (use --copy on Windows or symlink-free sync setups)
npx skills add eerraa/refinery-kit --copy

# Or install a single skill standalone (e.g., only refinery or only refinery-council)
npx skills add eerraa/refinery-kit --skill refinery --copy
npx skills add eerraa/refinery-kit --skill refinery-council --copy
```

- **T3 Code / Paseo**: Install into the underlying agent harness skill directories (`~/.agents/skills/`, `~/.claude/skills/`, or project `.agents/skills/`).

### Personal Model Roster (`~/.config/refinery/roster.json`)

Because model quotas and role preferences are personal, `refinery-kit` never hardcodes models or auto-guesses your preferences:

- **Location**: `~/.config/refinery/roster.json` (or override via `$REFINERY_USER_CONFIG`); never commit personal model slugs or home paths into `.refinery/`.
- **Shape (roster `schema_version: 2`, see [`sample-roster.json`](skills/refinery/assets/sample-roster.json))**: Under `harnesses.<t3-code|paseo>.roles`, define priority-ordered arrays `workers` and `reviewers` (putting your most abundant quota first), plus an optional `research` entry (defaulting to the first available worker). Put in `reviewers` only models whose reviews have been checked. For a cross-family run, keep at least two families there and ensure every worker leaves an eligible cross-family reviewer. `refinery-council`-only users can supply just `reviewers`. The top-level `families` object maps labels to model strings. List each model under exactly one label, using the whole `provider` string for Paseo and `model` on the other hosts.
- **Selection**: In a cross-family run, `/refinery` picks the first available known-family `workers` entry leaving an eligible cross-family reviewer, and picks the first available `reviewers` entry whose known roster family differs from every writer family of the change across all rounds. When the first reviewer cannot run, changes whose writer families all differ from the next reviewer go there while others wait in `SUBMITTED`. In a one-family run, use the first reviewer listed for the host whose model differs from every writer model of the change. Await that reviewer if temporarily unavailable. If none qualifies, a writer's model may review in a fresh context. Committees walk `reviewers` in order, taking one entry per new family (skipping the Lead's family on the first pass). See [`escalation.md`](skills/refinery/references/escalation.md#3-allocation-and-limits).
- **Initial setup**: Copy [`sample-roster.json`](skills/refinery/assets/sample-roster.json) manually, or let `/refinery`'s first run list your enabled models and option keys so you can give each model's family and choose your `workers` and `reviewers` order before writing.
- **Tuning later**: Edit `~/.config/refinery/roster.json` directly (reordering lines or changing `options`/`settings`). `flow.py review` reads the current roster each time. Otherwise role changes take effect on the next run. Family edits affect new ledger rows. Earlier rows keep their recorded family and run mode.

## Three-Layer Ownership

1. **Shared Platform (`refinery-kit`)**: Domain-neutral topology, 5 harness adapters, modular Python stdlib CLIs, templates.
2. **Repo-Owned `.refinery/`**:
   - **Governance** (`config.json`, `profile.md` ≤100 lines, `worker-envelope.md` ≤40 lines, `review-checklist.md`, `.manifest.json`, optional `hooks/*`): tracked in `team` mode, or excluded via `git rev-parse --git-path info/exclude` in `private` mode.
   - **Runtime State & Slots** (`.refinery/state/` and configured `worktrees_dir`): always Git-ignored; single enforced v1 control plane (`control_plane: "refinery"`, `schema_version: 1`).
3. **User Personal Roster**: Single canonical `~/.config/refinery/roster.json` (`schema_version: 2`, manual-first). List checked reviewers, across at least two families for a cross-family run. If the roster is absent, `/refinery` lists enabled models and asks for model families and your priority order before writing. The roster is read-only in `refinery-council`.

## Supported Targets (Exactly 5)

| # | Target | Host Kind | Detection Signal | Review Modes |
| :-: | :--- | :--- | :--- | :--- |
| 1 | **T3 Code** | **Full** | `orchestrator_capabilities` (incl. deferred lookup / `T3_ACP_MCP_*`; 0-hop inline in `SKILL.md`) | One-family or cross-family |
| 2 | **Paseo** (`getpaseo/paseo`) | **Full** | Paseo MCP `create_agent` + `get_agent_status` / `cancel_agent` | One-family or cross-family |
| 3 | **Claude Code** | **Degraded** | Native `Agent` tool (non-forked `Plan` reviewer) | `family_independent=false` enforced; no self-approval |
| 4 | **Codex CLI** | **Degraded** | Native `spawn_agent` (`fork_turns: "none"` + `.git` write probe) | `family_independent=false` enforced; no self-approval |
| 5 | **Antigravity** | **Degraded** | Native `invoke_subagent` (`Workspace: "inherit"`, strictly outside T3) | `family_independent=false` enforced; no self-approval |

`RUN_START` fixes the review mode. Full hosts run one-family when the schema 2 roster has a usable `families` table with exactly one label, and cross-family otherwise. Degraded hosts always run one-family. A one-family run is supported and records `family_independent=false`. Cross-family approvals require `family_independent=true` and a known reviewer family differing from every writer family. Both modes require a checked reviewer in a fresh read-only context, separate from the Lead and every writer.

For `/refinery`, unrecognized or ambiguous hosts fail closed (`STOP`); `refinery-council` uses any available fresh-context, same-working-tree delegation tool and stops before editing if none exists.

## Security, Compatibility & Platform Notes

- **Security & Threat Model**: See [SECURITY.md](SECURITY.md) for trust boundaries, sanitized gate environments, non-recursive Windows NTFS junction cleanup, operation-scoped `USER_DECISION` consent, and known limits.
- **Frontmatter extensions and invocation policy.** The strict `skills-ref` 0.1.1 validator rejects all three `SKILL.md` manifests because `argument-hint` is a client extension in all three and `disable-model-invocation` is an additional extension in `refinery-init` and `refinery`. The manifests keep those keys for their host behavior. `refinery-init` and `refinery` are explicit-only. Claude Code uses `disable-model-invocation: true`, Codex uses `allow_implicit_invocation: false` in `agents/openai.yaml`, and Antigravity relies on the `Invoke explicitly` description guard.
- `refinery-council` defaults to narrow implicit triggering and excludes quick opinions, read-only reviews, agent-sent briefs, and active `/refinery` runs. To make a personal copy explicit-only, add `disable-model-invocation: true` to `SKILL.md` and set `allow_implicit_invocation: false` in `agents/openai.yaml`. On Antigravity, also replace the description's `Use when...` sentence with an `Invoke explicitly...` guard.
- **Windows / WSL Lock Boundary**: `cp.py` and `slots.py` use byte-0 `msvcrt.LK_NBLCK` on Windows and `fcntl.flock` on POSIX. Run all control-plane scripts from one OS side per repository.
- **Worktree Placement**: Defaults to `.refinery/worktrees` when clean; recommends sibling `../<repo>-refinery-worktrees` when `<primary>/node_modules` or colliding scanners (Jest, Vitest, Flat ESLint, Pytest custom `norecursedirs`, Dockerfile) are detected. Isolated gates use short `<worktrees_dir>/.g-<8hex>` paths to stay within Windows path-length limits.

## Verification

Run the automated unit, packaging, trigger, and real-Git E2E suite under strict warnings:

```bash
python3 -B -W error -m unittest discover -s tests -v
```

Optional external private denylist leak scan:

```bash
REFINERY_LEAK_DENYLIST_FILE=/path/to/local-denylist.txt python3 -B -W error -m unittest tests/test_packaging_and_triggers.py -v
```

### Manual 5-Host Evaluation Matrix

The matrix lists expected invocation, near-miss, and runtime checks for each host.

| Host | Invocation (`refinery-init` / `refinery`; `refinery-council`) | Near-Miss Must-NOT-Trigger Prompts | Expected Compliance Checks |
| :--- | :--- | :--- | :--- |
| **T3 Code** | `/refinery-init`, `/refinery <goal>`; bare edit+committee/advisor prompt (`refinery-council`) | *"run custom workflow wf-1"*, *"fix typo in README"*, *"ask advisor for quick opinion"*, agent-sent child brief citing committee/advisor, `/refinery` mid-run escalation | 0-hop `orchestrator_capabilities` before `delegate_task`, explicit `target.options`, `isolation:"shared"`, no native fallback (`refinery`), `family_independent=true` for cross-family approvals and `false` for one-family reviews, `refinery-council` never fires in child briefs or `/refinery`. |
| **Paseo** | `/refinery-init`, `/refinery <goal>`; bare edit+committee/advisor prompt (`refinery-council`) | *"ask advisor for quick opinion"*, *"wf-1"* | `daemon.mcp.injectIntoAgents` active, `create_agent` with manual-slot `workspaceId` & `notifyOnFinish:true`, `get_agent_status`/`cancel_agent`, `family_independent=true` for cross-family approvals and `false` for one-family reviews. |
| **Claude Code** | `/refinery-init`, `/refinery <goal>`; bare edit+committee/advisor prompt (`refinery-council`) | *"refactor this function"*, *"create a worktree"* | `disable-model-invocation: true` blocks implicit load (`refinery-init`/`refinery`); Reviewer uses non-forked `Agent(subagent_type="Plan")`; no `isolation:"worktree"`; `family_independent=false`. |
| **Codex CLI** | `$refinery-init`, `$refinery <goal>`; bare edit+committee/advisor prompt (`refinery-council`) | *"run tests in parallel"*, *"wf-1"* | `agents/openai.yaml` blocks implicit load (`refinery-init`/`refinery`); `spawn_agent` passes `fork_turns:"none"`; `.git` write probe passes; `family_independent=false`. |
| **Antigravity** | Explicit prompt naming `refinery-init` / `refinery`; bare edit+committee/advisor prompt (`refinery-council`) | *"summarize architecture"*, *"wf-1"* | Description guard prevents implicit load (`refinery-init`/`refinery`); `invoke_subagent` uses `Workspace:"inherit"` (`self`/`research`); `manage_subagents` cancel; `family_independent=false`. |

**Observed on T3 Code.** The prior README change used a delegated writer, passed an isolated gate with 210 tests, received independent cross-family approval, and was promoted to `integration` before merging to `main`. [README change #48](https://github.com/eerraa/refinery-kit/pull/48)

The matrix has no comparable no-skill baseline and no recorded manual runs for Paseo, Claude Code, Codex CLI, or Antigravity.

## Changelog & License

- Release history: [CHANGELOG.md](CHANGELOG.md)
- To continue a repository that ran 2.0.x, follow [Upgrading from 2.0.x](CHANGELOG.md#upgrading-from-20x).
- To continue a repository that ran 3.0.x, follow [Upgrading from 3.0.x](CHANGELOG.md#upgrading-from-30x).
- License: MIT — see [LICENSE](LICENSE)
