---
name: refinery
description: Executes a repository's .refinery/ multi-agent workflow with manual Git worktree slots, independent review, isolated gates, and wave promotion across T3 Code, Paseo, Claude Code, Codex CLI, or Antigravity. Invoke explicitly to run refinery orchestration.
license: MIT
disable-model-invocation: true
argument-hint: "[goal or change]"
---

# Refinery Orchestrator (`refinery`)

Run `<skill-dir>/scripts/*.py` with `python3` (`py -3` on Windows). `<state>` is `<repo>/.refinery/state`. Keep input files outside the checkout or in a folder Git ignores in the primary checkout.

## Hard Invariants (NEVER)
- **Child role guard**: If invoked as a delegated writer or reviewer, stop and never run `refinery` or start agents.
- **Lead context**: A Lead session spanning several changes holds no per-change detail: outside a `--self` build, never edit tracked files, author commits, or read multi-KB logs or diffs; read the charter, `flow.py next` and short receipts.
- **Lead builds**: Self-build only with `flow.py start --self`; without a light `policy` it ends the session when promoted or stopped.
- **Promotion**: Promote only with `flow.py land` or `slots.py promote`, which load trusted governance (committed in team mode, primary disk in private mode). A protected target needs the owner's `USER_DECISION decision=APPROVE action=promote-protected candidate_sha=<sha>`; a `.refinery/` change needs `action=governance-change` and `--allow-governance-change`.
- **Review**: One-family runs are supported (`family_independent=false`). State the mode at `RUN_START` and close. Both modes use a checked, fresh read-only subagent, never the Lead or a writer of the change. Follow [reviewer allocation](references/escalation.md#3-allocation-and-limits).
- Never invoke `refinery-council` during a run or create harness-managed worktrees.

## 1. Harness detection (fail-closed)
The first matching row wins; never fall back. Read only the matched adapter. `RUN_START` fixes review mode (§3).

|Priority|Target (`harness`)|Host kind|Signal|Adapter|
|:-:|:--|:--|:--|:--|
|1|T3 Code (`t3-code`)|Full|`orchestrator_capabilities` (try one deferred tool lookup first) or `T3_ACP_MCP_CALL` / `T3_ACP_MCP_NODE` set; NEVER match `delegate_task` alone|§2; [t3-code.md](references/adapters/t3-code.md) only if the roster or required role arrays are missing or the host's MCP tools are absent|
|2|Paseo (`paseo`)|Full|`create_agent` with `get_agent_status` / `cancel_agent`|[paseo.md](references/adapters/paseo.md)|
|3|Claude Code (`claude-code`)|Degraded|native `Agent`|[claude-code.md](references/adapters/claude-code.md)|
|4|Codex CLI (`codex-cli`)|Degraded|native `spawn_agent`|[codex-cli.md](references/adapters/codex-cli.md)|
|5|Antigravity (`antigravity`)|Degraded|native `invoke_subagent` outside T3|[antigravity.md](references/adapters/antigravity.md)|
|—|Other / Ambiguous|STOP|no match or conflicting signals (Hermes, standalone Pi)|refuse and report|

## 2. T3 Code rules
1. Call `orchestrator_capabilities` once per thread before the first `delegate_task`; its `models` lists are short (`omittedModels`), so only a `delegate_task` error makes a roster model unavailable.
2. Roster: `$REFINERY_USER_CONFIG`, else `~/.config/refinery/roster.json` ([sample roster](assets/sample-roster.json)); schema 2 `harnesses.<harness>.roles` has priority-ordered `workers` and `reviewers`. Pass `model` verbatim as `--model`. The `families` table gives model families. In cross-family runs, `reviewers` holds checked models from ≥2 families and `unknown` never qualifies.
3. In cross-family runs, choose the first available known-family `workers` entry leaving an eligible reviewer and, in `SUBMITTED`, the first available `reviewers` entry whose family differs from every writer's. See [allocation, waiting and limits](references/escalation.md#3-allocation-and-limits).
4. Missing roster or role arrays: never pick roles yourself. List every `canRunChildTask: true` provider's models and option keys. Report `omittedModels` counts. Ask for each model's family and `workers`/`reviewers` order. Mark unmapped ids ineligible for cross-family runs. Show path and draft JSON with both. Write only after approval.
5. `delegate_task` with `mode: "async"`, `isolation: "shared"`, `role` `implementation` or `review`, the entry's `providerInstanceId` and `model`, and `target.options` as an object (`{}` clears; never omit; convert legacy option arrays to objects); omit `runtimeMode`; `delegate_task` takes no `cwd`. Task names the brief (which names the slot).
6. Every review is a fresh `delegate_task`, never `t3_thread_send`; never `t3_thread_send` to a top-level thread without `t3_thread_read` in the same turn.
7. Never poll `task_status`; cancel unneeded runs with `task_cancel(taskId)`.
8. Record each `delegate_task` handle. On resume, including after a `server restart` notice, call `task_status` once per handle from `flow.py next`. See [escalation.md §4](references/escalation.md#4-restart).
9. Never use native subagents (`Agent`, `spawn_agent`, `invoke_subagent`) or T3 worktrees (`isolation: "worktree"`, `t3_worktree_handoff`).

## 3. Start of a run
1. Preflight: `slots.py --repo "<repo>" init`, then `check.py --repo "<repo>" --strict`; fix errors (torn ledger line, leftover gate worktree or pending journal: `check.py --reconcile`).
2. Before the first change: `cp.py "<state>" event RUN_START harness=<harness> lead_model="<model>" goal="<goal>"`. Full hosts run one-family with a usable one-label `families` table, cross-family otherwise. Degraded hosts always run one-family.
3. Record the run's charter (goal, limits, priorities; at most 16 KB): `flow.py charter FILE`. Start with standing decisions and active and superseded requirements. Record it again when they change.
4. Report roster entries the host cannot run before the first `start`. A model missing only from a shortened list stays unconfirmed until dispatched.

## 4. The loop
Run `next` for each change's allowed verb and `next --direction` at session start, after compaction and at handover.
- `plan FILE`: store a [contract](references/contract.md) (Mode B default; Mode A exception).
- `start C --slot S --base REF (--model M | --self)`: reserve slot, write brief unless `--self`, dispatch ([contract.md](references/contract.md#6-start-and-self-builds)).
- `submit C --sha SHA`: check slot, scope, tests and gate (`checks.fast_cmd` if `checks.gate_at_submit` is `false`). Submit READY commits; stop on a BLOCKED answer. Plan any returned criteria or test changes before the first `submit`. A failed submit leaves the ledger and lease unchanged.
- `review C --model M [--replace] [--fallback REASON]` ([review.md](references/review.md)): write brief; dispatch fresh read-only reviewer (brief and writer concerns).
- `verdict C --file F [--rule ID=pass|fail:REASON]... [--dismiss Fn:REASON]... [--dry-run]`: record reviewer JSON, rulings and dismissals ([review.md](references/review.md#2-answers-findings-and-rulings)).
- `fix C --slot S (--model M | --self)`: a fix round in start's slot and mode ([review.md](references/review.md#3-reviews-and-fix-rounds)).
- `handover C --model M --reason TEXT`: another model continues a writer round ([outage.md](references/outage.md)).
- `land C... [--target B] [--dry-run] [--allow-governance-change]`: promote READY changes in merge order to an allowed target. Reuse matching tree receipts or gate the candidate tree. `--dry-run` gates if needed without promoting.
- With a `policy`, read [adaptive.md](references/adaptive.md) first.
- `stop C --reason TEXT`: stop a live or READY change, freeing its slot.
- `charter FILE`; `rule TEXT [--change C]`: record direction; a ruling (`mode=A:`, `repairs`).
- `next [C] [--all] [--direction]`: print states. Without C, settled changes require `--all`.
- `report`: see §5.

If a gate can outlast the shell timeout, background `submit` or `land` and await completion. Read [escalation.md](references/escalation.md) when a step fails and [outage.md](references/outage.md) when a model cannot run.

PLANNED, BUILDING, SUBMITTED, REVIEWING, then READY or REWORK. A fix continues through FIXING, SUBMITTED and REVIEWING to READY, STOPPED or, once, REWORK again. `stop` gives STOPPED; `land` makes READY PROMOTED. READY means the review chain is complete and the gate still decides promotion. Only rows these verbs write (`flow`) move a state. After any stop, re-plan under a new id only as allowed by [escalation](references/escalation.md#1-what-stops-a-change).

Record only the owner's decisions as `USER_DECISION`.

## 5. Close
Run `flow.py report` and report its totals, rulings and dismissals, each stopped or flagged change with its reason, and Lead or writer decision lines as risks (never as owner time).
