---
name: refinery
description: Executes a repository's .refinery/ multi-agent workflow with manual Git worktree slots, independent review, isolated gates, and wave promotion across T3 Code, Paseo, Claude Code, Codex CLI, or Antigravity. Invoke explicitly to run refinery orchestration.
license: MIT
disable-model-invocation: true
argument-hint: "[goal or change]"
---

# Refinery Orchestrator (`refinery`)

Run `<skill-dir>/scripts/*.py` with `python3` (`py -3` on Windows). `<state>` is `<repo>/.refinery/state`; keep input files outside the checkout.

## Hard Invariants (NEVER)
- **Child role guard**: If you were invoked as a delegated worker or reviewer, STOP: never run `refinery` or start agents.
- **Lead context**: No context that outlives a change may hold that change's detail: a Lead session that spans several changes never edits tracked files, authors commits, or reads multi-KB logs or diffs; it reads the charter, `flow.py next` and short receipts.
- **Lead builds**: Build a change yourself only with `flow.py start --self`, in a session that ends when that change is promoted or stopped.
- **Promotion**: Promote only with `flow.py land` or `slots.py promote`, which load trusted governance (committed in team mode, SHA-pinned in private mode). A protected target needs the owner's `USER_DECISION decision=APPROVE action=promote-protected candidate_sha=<sha>`; a `.refinery/` change needs `action=governance-change` and `--allow-governance-change`.
- **Degraded-mode honesty**: On single-family (Degraded) hosts reviews record `family_independent=false`: say so at `RUN_START` and at the close, and never review your own work.
- NEVER invoke `refinery-council` during a run or create harness-managed worktrees.

## 1. Harness detection (fail-closed)
The first matching row wins; never fall back. Read only the matched adapter.

|Priority|Target (`harness`)|Mode|Signal|Adapter|
|:-:|:--|:--|:--|:--|
|1|T3 Code (`t3-code`)|Full|`orchestrator_capabilities` (try one deferred tool lookup first) or `T3_ACP_MCP_CALL` / `T3_ACP_MCP_NODE` set; NEVER match `delegate_task` alone|§2, [t3-code.md](references/adapters/t3-code.md)|
|2|Paseo (`paseo`)|Full|`create_agent` with `get_agent_status` / `cancel_agent`|[paseo.md](references/adapters/paseo.md)|
|3|Claude Code (`claude-code`)|Degraded|native `Agent`|[claude-code.md](references/adapters/claude-code.md)|
|4|Codex CLI (`codex-cli`)|Degraded|native `spawn_agent`|[codex-cli.md](references/adapters/codex-cli.md)|
|5|Antigravity (`antigravity`)|Degraded|native `invoke_subagent` outside T3|[antigravity.md](references/adapters/antigravity.md)|
|—|Other / Ambiguous|STOP|no match or conflicting signals (Hermes, standalone Pi)|refuse and report|

## 2. T3 Code rules
1. Call `orchestrator_capabilities` once per thread before the first `delegate_task`; its `models` lists are short (`omittedModels`), so only a `delegate_task` error makes a roster model unavailable.
2. Roster: `$REFINERY_USER_CONFIG`, else `~/.config/refinery/roster.json` (template `assets/sample-roster.json`); `harnesses.<harness>.roles` lists `workers` and `reviewers` by priority (`reviewers` defaults to `workers`; v1 `worker`/`worker_alt`/`reviewer`/`reviewer_alt` read as those lists). Pass the entry's `model` as `--model`; its family is inferred from that string, and `unknown` never qualifies.
3. Writer: the first available known-family `workers` entry that leaves an eligible reviewer; reviewer: the first available `reviewers` entry whose family differs from every writer's. None eligible: STOP.
4. No roster: never pick roles yourself. List every `canRunChildTask: true` provider's models by family with exact option keys, report `omittedModels` counts, mark `unknown`-family ids ineligible, ask for the `workers` and `reviewers` order, show the path and exact JSON, and write only after approval.
5. `delegate_task` with `mode: "async"`, `isolation: "shared"`, `role` `implementation` or `review`, the entry's `providerInstanceId` and `model`, and `target.options` as an object (`{}` clears; never omit; convert legacy arrays); omit `runtimeMode`. It takes no `cwd`: the task names the brief, which names the slot.
6. Every review is a fresh `delegate_task`, never `t3_thread_send`; never `t3_thread_send` to a top-level thread without `t3_thread_read` in the same turn.
7. Never poll `task_status`; cancel unneeded runs with `task_cancel(taskId)`.
8. After a `server restart` notice, call `task_status` once per in-flight `taskId` and check `git log -1` in each slot before dispatching again.
9. NEVER use native subagents (`Agent`, `spawn_agent`, `invoke_subagent`) or T3 worktrees (`isolation: "worktree"`, `t3_worktree_handoff`).

## 3. Start of a run
1. Preflight: `slots.py --repo "<repo>" init` (idempotent), then `check.py --repo "<repo>" --strict`; fix every error (pending promotion journal: `check.py --reconcile`).
2. Before the first change: `cp.py "<state>" event RUN_START harness=<harness> lead_model="<model>" goal="<goal>"`.
3. Record the run's charter (goal, limits, priorities; at most 16 KB): `flow.py charter FILE`.

## 4. The loop
`flow.py --repo "<repo>" next` prints the charter, recent rulings and each change's allowed verb; run it. Read [references/flow.md](references/flow.md) first.
- `plan FILE`: store a contract.
- `start C --slot S --base REF (--model M | --self)`: reserve slot, write brief (none for `--self`), dispatch.
- `submit C --sha SHA`: check slot, scope, tests and run the gate (tree-keyed receipt; `checks.fast_cmd` if `checks.gate_at_submit` is `false`).
- `review C --model M`: write review brief; dispatch fresh reviewer.
- `verdict C --file F [--rule ID=pass|fail:REASON]... [--dismiss Fn:REASON]...`: record the reviewer's JSON.
- `fix C --slot S (--model M | --self)`: one fix round in start's slot and mode.
- `land C...`: promote READY changes (reuses a matching tree receipt; merges and gates a new tree).
- `stop C --reason TEXT`: stop a live change and free its slot.
- `charter FILE`: record the run's direction.
- `rule TEXT [--change C]`: record a one-line ruling.
- `next [C] [--all]`: print states.
- `report`: print times, builds and reviews.

A finding blocks only when, on default configuration with trusted parts behaving, reviewed commits break a contract criterion or invariant; else a note ([references/review.md](references/review.md)).

When `land` refuses a conflict, stop the conflicting change with `flow.py stop` and plan its work again as a new change based on the target's new head; [references/escalation.md](references/escalation.md) covers stopped changes, runs that fail to start, owner decisions and restarts.

## 5. Close
Run `flow.py report` and report its totals and each stopped change with its reason.
