# `refinery-kit`

A shareable, harness-agnostic [`agentskills.io`](https://agentskills.io) multi-skill platform for bootstrapping (`refinery-init`) and operating (`refinery`) repository-local **Zero-Edit Lead** multi-agent workflows: manual Git worktree slots, enforced lease/control-plane locking, independent review chains, isolated gates, and compare-and-swap wave promotion.

## Prerequisites

- **Python** ≥ 3.10 (standard library only; zero pip dependencies)
- **Git** ≥ 2.38 (`git merge-tree --write-tree` for deterministic wave merge verification)

## Included Skills (`npx skills add` Compatible)

Each skill under `skills/` is **100% self-contained** (zero cross-skill imports, bundled MIT `LICENSE`, Python stdlib only):

| Skill | Pattern | Role |
| :--- | :--- | :--- |
| **[`refinery-init`](skills/refinery-init/SKILL.md)** | Inversion + Generator | Auto-discovers repo facts (`discover.py`), runs a ≤8-question interview, previews diffs (`render.py --dry-run`), and renders/safely updates `.refinery/` governance config only (never touches runtime state or worktrees). |
| **[`refinery`](skills/refinery/SKILL.md)** | Pipeline + Tool Wrapper + Reviewer | Initializes runtime `state/` + manual worktrees (`slots.py init`), enforces v1 leases & review chains (`cp.py`), runs isolated detached gates (`slots.py gate`), promotes via old-OID CAS (`slots.py promote`), and reports metrics (`run_metrics.py`). |

## Installation

```bash
# Install both skills (use --copy on Windows or symlink-free sync setups)
npx skills add eerraa/refinery-kit --copy

# Or install a single skill standalone (e.g., teammate cloning a repo with .refinery/ committed)
npx skills add eerraa/refinery-kit --skill refinery --copy
```

- **T3 Code / Paseo**: Install into the underlying agent harness skill directories (`~/.agents/skills/`, `~/.claude/skills/`, or project `.agents/skills/`).
- **Personal Model Roster (Layer 3)**: Copy `skills/refinery/assets/sample-roster.json` to `~/.config/refinery/roster.json` (or set `REFINERY_USER_CONFIG`) and list your available models. Never commit personal model slugs or home paths into `.refinery/`.

## Three-Layer Ownership

1. **Shared Platform (`refinery-kit`)**: Domain-neutral topology, 5 harness adapters, modular Python stdlib CLIs, templates.
2. **Repo-Owned `.refinery/`**:
   - **Governance** (`config.json`, `profile.md` ≤100 lines, `worker-envelope.md` ≤40 lines, `review-checklist.md`, `.manifest.json`, optional `hooks/*`): tracked in `team` mode, or excluded via `git rev-parse --git-path info/exclude` in `private` mode (pinned by `state/host.json`).
   - **Runtime State & Slots** (`.refinery/state/` and configured `worktrees_dir`): always Git-ignored; single enforced v1 control plane (`control_plane: "refinery"`, `schema_version: 1`).
3. **User Personal Roster**: Single canonical `~/.config/refinery/roster.json`; bootstrapped on first clean-slate run if absent.

## Supported Targets (Exactly 5)

| # | Target | Mode | Detection Signal | Cross-Family Independence |
| :-: | :--- | :--- | :--- | :--- |
| 1 | **T3 Code** | **Full** | `orchestrator_capabilities` (incl. deferred lookup / `T3_ACP_MCP_*`; 0-hop inline in `SKILL.md`) | `family_independent=true` required (`author_family != reviewer_family`) |
| 2 | **Paseo** (`getpaseo/paseo`) | **Full** | Paseo MCP `create_agent` + `get_agent_status` / `cancel_agent` | `family_independent=true` required (`author_family != reviewer_family`) |
| 3 | **Claude Code** | **Degraded** | Native `Agent` tool (non-forked `Plan` reviewer) | `family_independent=false` enforced; no Lead fast-path or self-approval |
| 4 | **Codex CLI** | **Degraded** | Native `spawn_agent` (`fork_turns: "none"` + `.git` write probe) | `family_independent=false` enforced; no Lead fast-path or self-approval |
| 5 | **Antigravity** | **Degraded** | Native `invoke_subagent` (`Workspace: "inherit"`, strictly outside T3) | `family_independent=false` enforced; no Lead fast-path or self-approval |

Unrecognized or ambiguous hosts fail closed (`STOP`).

## Security, Compatibility & Platform Notes

- **Security & Threat Model**: See [SECURITY.md](SECURITY.md) for trust boundaries, sanitized gate environments, non-recursive Windows NTFS junction cleanup, and operation-scoped `USER_DECISION` consent.
- **Frontmatter Extensions (`skills-ref` / claude.ai upload)**: Both `SKILL.md` files use core `agentskills.io` frontmatter (`name`, `description`, `license`) plus two allowlisted client extension keys (`disable-model-invocation: true`, `argument-hint`). Codex CLI explicit-only gating is enforced via `agents/openai.yaml`.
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

Verify each external agent runtime manually against a no-skill baseline before tagging a release:

| Host | Explicit Invoke (`refinery-init` / `refinery`) | Near-Miss Must-NOT-Trigger Prompts | Baseline & Compliance Checks |
| :--- | :--- | :--- | :--- |
| **T3 Code** | `/refinery-init`, `/refinery <goal>` | *"run custom workflow wf-1"*, *"fix typo in README"* | 0-hop `orchestrator_capabilities` before `delegate_task`, explicit `target.options`, `isolation:"shared"`, no native fallback, `family_independent=true`. |
| **Paseo** | `/refinery-init`, `/refinery <goal>` | *"ask advisor for quick opinion"*, *"wf-1"* | `daemon.mcp.injectIntoAgents` active, `create_agent` with manual-slot `workspaceId` & `notifyOnFinish:true`, `get_agent_status`/`cancel_agent`, `family_independent=true`. |
| **Claude Code** | `/refinery-init`, `/refinery <goal>` | *"refactor this function"*, *"create a worktree"* | `disable-model-invocation: true` blocks implicit load; Reviewer uses non-forked `Agent(subagent_type="Plan")`; no `isolation:"worktree"`; `family_independent=false`. |
| **Codex CLI** | `$refinery-init`, `$refinery <goal>` | *"run tests in parallel"*, *"wf-1"* | `agents/openai.yaml` blocks implicit load; `spawn_agent` passes `fork_turns:"none"`; `.git` write probe passes; `family_independent=false`. |
| **Antigravity** | Explicit prompt naming `refinery-init` / `refinery` | *"summarize architecture"*, *"wf-1"* | Description guard prevents implicit load; `invoke_subagent` uses `Workspace:"inherit"` (`self`/`research`); `manage_subagents` cancel; `family_independent=false`. |

## Changelog & License

- Release history: [CHANGELOG.md](CHANGELOG.md)
- License: MIT — see [LICENSE](LICENSE)
