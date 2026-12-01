---
name: refinery
description: Executes a repository's .refinery/ Zero-Edit Lead workflow with manual Git worktree slots, independent review, isolated gates, and wave promotion across T3 Code, Paseo, Claude Code, Codex CLI, or Antigravity. Invoke explicitly to run refinery orchestration.
license: MIT
disable-model-invocation: true
argument-hint: "[goal, ticket, or stage]"
---

# Refinery Orchestrator (`refinery`)

Domain-neutral Zero-Edit Lead orchestration pipeline for repositories initialized with `.refinery/`. Scripts under `<skill-dir>/scripts/` enforce locks, leases, review chains, isolated gates, and compare-and-swap promotions deterministically.

## Hard Invariants (NEVER)
- **Lead context (replaces Zero-Edit Lead)**: No context that outlives a change may hold that change's detail. A Lead session that spans several changes NEVER edits tracked repository files, authors commits, or reads multi-KB raw logs or diffs; it reads the charter, `flow.py next` and short receipts. A Lead builds a change itself only through `flow.py start --self`, in a session that ends when that change is promoted or stopped. Merges are made by `flow.py land`, not by hand. NEVER invoke `refinery-council` during an active `/refinery` run or create harness-managed worktrees (`isolation: "worktree"`, Paseo worktree workspaces, Claude worktrees, or Antigravity branched workspaces).
- **Child role guard**: If you were invoked as a delegated worker or reviewer subagent, STOP immediately — NEVER run `refinery` or spawn child agents.
- **Fail-closed harness detection**: Detect the active harness strictly in Priority order (§1) with **T3 Code checked FIRST**. If no supported target matches or signals are ambiguous (e.g., Hermes, standalone Pi, unavailable required reviewer), STOP and report — NEVER silently fall back.
- **Atomic slot prepare & reserve**: NEVER assign or reset an active (`IN_PROGRESS`/`PREPARING`/`PINNED`) slot lease, and NEVER manually transition `IDLE`/`PINNED -> IN_PROGRESS` via `cp.py set`. Always prepare and reserve in one command: `slots.py prepare <slot> --base <ref> --ticket <id> --reserve`.
- **Trusted governance & verified promotion**: Lead promotes ONLY via `slots.py promote` (reads trusted `<integration_head>:.refinery/` or private `<primary>/.refinery/`, verifies exact-SHA `APPROVED` review chain, Lead-owned isolated gate result, `--no-ff` wave membership, first-parent ancestry, clean checked-out target, old-OID CAS `update-ref`, and `read-tree -u -m` sync). Changes to `.refinery/**` require a candidate-SHA `USER_DECISION` event + `--allow-governance-change`.
- **Materiality & cap-2 review**: Blocking `REWORK` MUST cite an evidenced defect reachable in a supported configuration with exact location, trigger, and acceptance consequence. `cp.py` enforces cap 2 as the rework budget in [references/review.md](references/review.md) section 3; 2 consecutive rounds of the same finding `class` return to Lead to re-scope criteria.
- **Degraded-mode honesty**: Single-family hosts (`claude-code`, `codex-cli`, `antigravity`) NEVER allow Lead fast-path or self-approval, require fresh-context read-only subagent review, and enforce `family_independent=false` in `cp.py`.
- **Close hygiene**: At stage/session close, run `cp.py <state> archive`, then `run_metrics.py <state> --since last --append`, then report metrics.

## 1. Harness Detection & 0-Hop T3 Code Binding

Evaluate top-to-bottom; first match wins. Pin detected `harness` + `lead_model` in `RUN_START`.

| Priority | Target | Mode | Detection Signal | Adapter Reference |
| :-: | :--- | :--- | :--- | :--- |
| 1 | **T3 Code** | **Full** | `orchestrator_capabilities` tool present *(try deferred/tool_search lookup once before calling absent; also check `T3_ACP_MCP_CALL` / `T3_ACP_MCP_NODE` env; NEVER match `delegate_task` alone)* | Inline below + [t3-code.md](references/adapters/t3-code.md) |
| 2 | **Paseo** | **Full** | Paseo MCP (`create_agent` + `get_agent_status` / `cancel_agent`, without T3) | [paseo.md](references/adapters/paseo.md) |
| 3 | **Claude Code** | **Degraded** | Native `Agent` tool (no T3/Paseo) | [claude-code.md](references/adapters/claude-code.md) |
| 4 | **Codex CLI** | **Degraded** | Native `spawn_agent` tool (no T3/Paseo) | [codex-cli.md](references/adapters/codex-cli.md) |
| 5 | **Antigravity** | **Degraded** | Native `invoke_subagent` tool (strictly outside T3 Code) | [antigravity.md](references/adapters/antigravity.md) |
| — | **Other / Ambiguous** | **STOP** | No match or conflicting signals | Refuse and report |

### T3 Code 0-Hop Rules (Active Immediately When Priority 1 Matches)
1. Call `orchestrator_capabilities` **once** per thread before your first `delegate_task`. Its per-provider `models` are a short list (`omittedModels`): a roster model absent there is not unavailable (any catalog model works) — only a `delegate_task` error counts as an outage.
2. Resolve models from the Layer 3 roster (`$REFINERY_USER_CONFIG` if set, else `~/.config/refinery/roster.json`; template `assets/sample-roster.json`; roster `schema_version: 2`). `harnesses.<harness>.roles` holds priority-ordered `workers` and `reviewers` lists (`reviewers` inherits `workers` if omitted) plus optional single `integrator`/`research` entries; pass the chosen entry verbatim (adapting legacy `[{"id","value"}]` option arrays to `{key: value}` when the live tool schema requires an object) and log its `model` (T3) / `provider` (Paseo) string as `model=`. Family is inferred by `cp.py` from that string (`unknown` never qualifies). Legacy roster v1 (`worker`/`worker_alt` → `workers`, `reviewer`/`reviewer_alt` → `reviewers`; ignore `quota_priority`) is read-only compatible.
   - **Selection**: worker = first available known-family `workers` entry with an eligible cross-family reviewer (advance on outage/quota/refusal and log `ESCALATION`); reviewer = first available `reviewers` entry of a known family ≠ the worker's (none → STOP before dispatch). Escalation advisor/committee pick from `reviewers` of a known family ≠ the Lead's; `integrator`/`research` default to the first available `workers` entry.
   - **Absent or incomplete roster (manual-first)**: NEVER auto-pick roles. List enabled models (`orchestrator_capabilities` or Paseo providers) grouped by inferred family with exact option keys (T3: inspect every `canRunChildTask: true` provider, report any `omittedModels` counts so the user can name any catalog model or request a `search`, and mark `unknown`-family IDs like Pi `default` ineligible), ask the user for their preferred `workers` and `reviewers` priority order (or "same order"), show the resolved path and exact JSON, and write only after explicit approval (preserving any other host blocks). Never modify an existing roster without approval.
3. Always pass `mode: "async"`, `isolation: "shared"`, and explicit `target.options: {"<key>": "<val>"}` (or `{}` to clear; never omit; use `[{"id": ..., "value": ...}]` only if an older T3 schema requires an array; omit `runtimeMode`).
4. `delegate_task` takes no `cwd`: put the assigned slot's absolute path in the brief AND check and record writer `READY` receipts with `slots.py receipt`.
5. Never poll `task_status`; cancel unneeded runs via `task_cancel(taskId)`.
6. Every new review or re-review MUST be a fresh `delegate_task` (never `t3_thread_send`).
7. Never call `t3_thread_send` on a top-level thread without calling `t3_thread_read` in the same turn.
8. On a `server restart` notice stopping delegates, call `task_status` once on in-flight `taskId`s and inspect `git log -1` in slots to salvage commits before re-dispatching.
9. **NEVER** fall back to native subagents (`Agent`/`spawn_agent`/`invoke_subagent`) or create T3-managed worktrees (`isolation: "worktree"`, `t3_worktree_handoff`).

## 2. Startup & PREFLIGHT Order (Strict Sequence)
Run via `python3` (or `py -3` on Windows). Never read script source into context unless debugging.
1. **Detect harness** (§1). Load the non-T3 adapter reference ONLY for the matched target. Read `.refinery/profile.md`, `.refinery/worker-envelope.md`, `.refinery/review-checklist.md`, and repo `AGENTS.md` (if present).
2. **Bootstrap check** (before `state/` exists):
   `python3 "<skill-dir>/scripts/check.py" --repo "<repo>" --bootstrap`
   *(In `team` mode, ensure `.refinery/` is committed on the integration branch before step 3; `slots.py init` loads committed governance only.)*
3. **Initialize runtime & worktrees** (idempotent — creates `state/` with immutable `schema_version: 1` & configured slots if absent):
   `python3 "<skill-dir>/scripts/slots.py" --repo "<repo>" init`
4. **Record `RUN_START`** (pins `harness` & `lead_model` for enforced review validation):
   `python3 "<skill-dir>/scripts/cp.py" "<state>" event RUN_START harness="<harness>" lead_model="<lead_model>" goal="<goal>"`
5. **Strict preflight** (validates worktrees, leases, ignore hygiene, scanner exclusions, Git ≥ 2.38, journal reconciliation):
   `python3 "<skill-dir>/scripts/check.py" --repo "<repo>" --strict`
   *(If an interrupted promotion journal exists, inspect and run `check.py --reconcile` first; on Codex CLI also run `check.py --probe-git-write`.)*

## 3. Pipeline State Machine

Provenance event fields require text (`key=value`) for `ticket`, `task_id`, `role`, `model`, `slot`, `status`, `verdict`, `harness`, `lead_model`, `candidate_sha`, `worker_sha`, and `review_sha`, and JSON booleans (`key:=true` or `key:=false`) for `lead_fast_path` and `family_independent`.

| Stage | Actor | Gate / Rule | Required Tooling |
| :--- | :--- | :--- | :--- |
| **PLAN** | Lead | Serialize shared interface/config tickets before file-disjoint leaf tickets. Keep `QUEUE.json` to live state only; analyses live in ledger or `detail` JSON files. | `cp.py <state> add <T> ...` / `set` |
| **DISPATCH** | Lead | Reserve & reset an `IDLE` slot atomically (2-phase lock), launch scoped delegate citing `.refinery/worker-envelope.md` + `owned_paths` + `base_sha`, then log `DISPATCH` (auto-binds `task_id` on the prepared lease; use `role=evidence` for check-only runs on an existing commit). | `slots.py prepare <slot> --base <sha> --ticket <T> --reserve` → launch → `cp.py event DISPATCH ticket=<T> task_id=<tid> role=<implementation\|evidence> model="<m>" slot=<slot>` |
| **RECEIPT** | Worker / Lead | Worker returns `<=500`-word receipt (`status`, `base_sha`, `worker_sha`, `slot`, `changed_files`, `checks_passed`, `open_risks`). Writer `READY` receipts go through `slots.py receipt` (checks git state, records `RECEIPT`, releases non-`PINNED` lease); `BLOCKED`/`FAILED`, evidence, review, or inspected-failure receipts still use `cp.py event RECEIPT`. | `slots.py receipt <slot> --task-id <tid> --worker-sha <sha>` *(other receipts: `cp.py event RECEIPT ticket=<T> task_id=<tid> status=<S> worker_sha=<sha>`)* |
| **REVIEW** | Reviewer / Lead | Read [references/review.md](references/review.md) on first review. Dispatch fresh read-only reviewer with `review_sha=<worker_sha>`, `.refinery/review-checklist.md`, and the materiality standard (section 1 of `references/review.md`, quoted or by absolute path). Full hosts require `author_family != reviewer_family`; degraded hosts always dispatch fresh subagent (`family_independent=false`) and forbid Lead fast-path. | `cp.py event DISPATCH ... role=review review_sha=<sha> slot=<slot>-readonly` → `RECEIPT status=<APPROVED\|REWORK\|BLOCKED\|CANCELLED\|FAILED>` → `cp.py event REVIEW ticket=<T> task_id=<rtid> candidate_sha=<sha> verdict=<APPROVED\|REWORK>` |
| **GATE** | Lead (`slots.py`) | Run isolated gate in a fresh detached worktree (`<worktrees_dir>/.g-<8hex>`) with sanitized env and trusted `config.json`. Holds `.gate.lock` for the full run (serializing overlapping gates/`promote`, and refusing concurrent `REVIEW`/`USER_DECISION`/`RUN_START` writes while a gate runs). Single ticket: `--tickets T1=<sha>`. Multi-ticket wave: Wave Integrator merges `--no-ff` on `staging` from `integration_head` (regenerating `generated_globs` once), then run gate with `--tickets T1=<sha1>,T2=<sha2>`. | `slots.py gate --candidate <sha> --base <H> --tickets <map>` → writes `<state>/gates/<sha>.json` |
| **PROMOTE** | Lead (`slots.py`) | Re-validates full review chain, Full-host `family_independent=true`, wave `--no-ff` membership + `merge-tree` exit 0, exact gate `ticket_shas`/`config_sha`/`cmd_sha`, operation-specific latest `USER_DECISION` (`decision=APPROVE action=<promote-protected\|governance-change>`), allowed target branch, clean checked-out target, old-OID CAS `update-ref`, `read-tree -u -m` sync, and atomic ledger/queue update. | `slots.py promote --candidate <sha> --expected-head <H> --tickets <map> [--target <branch>]` |
| **ARCHIVE** | Lead | Archive finished tickets, append run metrics, report concise summary (explicitly noting degraded `family_independent=false` if applicable). | `cp.py <state> archive` → `run_metrics.py <state> --since last --append` |

**Flow driver:** `scripts/flow.py` carries one change from a fixed contract to an approved commit with checked verbs (`plan`, `start`, `submit`, `review`, `verdict`, `fix`, `stop`, `next`); read [references/flow.md](references/flow.md) before using it.

## 4. Escalation & Restart Recovery
- Load [references/escalation.md](references/escalation.md) only when hitting `REWORK` cap 2, same-class 2-round re-scope, provider outage, evidence-limited vs reasoning-limited blockers, or mid-run restart recovery.
