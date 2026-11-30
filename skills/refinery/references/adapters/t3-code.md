# Harness Adapter: T3 Code (Full Orchestrator Mode)

> All 9 critical T3 invariants are embedded 0-hop inline inside `skills/refinery/SKILL.md`. Consult this file only for detailed schemas, roster lookup, and ACP fallback commands.

## 1. Detection (Priority 1 — Fail-Closed)
- Match when `orchestrator_capabilities` is present in tool declarations OR loads via deferred `tool_search` (try once before declaring absent) OR ACP fallback env (`T3_ACP_MCP_CALL` on Windows / `T3_ACP_MCP_NODE` on POSIX) is present.
- **Never** detect T3 from `delegate_task` alone (collides with other hosts such as Hermes).
- Pin `harness="t3-code"` and `lead_model="<model-id>"` in `RUN_START`.

## 2. Roster & Options
- Read the single Layer 3 user roster (`$REFINERY_USER_CONFIG` if set, else `~/.config/refinery/roster.json`; see `assets/sample-roster.json`, roster `schema_version: 2`). Follow [SKILL.md §1 rule 2](../../SKILL.md) for `workers`/`reviewers` priority selection, legacy v1 compatibility, and the manual-first absent-roster flow (never auto-pick roles).
- Call `orchestrator_capabilities` **once** per thread before the first `delegate_task` to confirm `providerInstanceId` and exact option keys (`effort`, `reasoningEffort`, `thought_level`, `thinking`, etc.). Its per-provider `models` are a short list (`omittedModels`): a roster model absent there is not unavailable (any catalog model works) — only a `delegate_task` error counts as an outage.
- **Roster drafting only** (absent/incomplete roster): inspect every provider with `canRunChildTask: true` (including multi-family wrappers such as `pi` and `antigravity`) from the initial `orchestrator_capabilities` call, group strictly by model-ID family, flag `unknown`-family IDs (e.g., Pi `default`) as ineligible, and report any `omittedModels` counts (the user can name any catalog model directly, or request targeted `orchestrator_capabilities(search="<term>")` calls if host policy permits; when merging searches, deduplicate by `(providerInstanceId, model.id)` and ignore empty `models` on non-matching providers).
- Infer model family strictly from model ID (`cp.py` enforces `author_family != reviewer_family` for `family_independent=true`).
- Always pass `target.options` as an object `{"<key>": "<val>"}` (or `{}` to clear; never omit; convert to `[{"id": "<key>", "value": "<val>"}]` only if an older T3 schema requires an array; omit `runtimeMode`).

## 3. Dispatch, Receipt, Review & Cancellation
- **Writer / Wave Integrator**:
  - `delegate_task(mode="async", isolation="shared", role="implementation", target={providerInstanceId, model, options}, task=<self-contained brief>)`.
  - Because `delegate_task` accepts no `cwd`, the brief MUST state the slot's absolute path, `base_sha`, `owned_paths`, and `.refinery/worker-envelope.md` absolute path.
  - At `RECEIPT`: check and record writer `READY` receipts with `slots.py receipt <slot> --task-id <tid> --worker-sha <sha>` (use `cp.py event RECEIPT` for `BLOCKED`/`FAILED`, evidence, review, or inspected-failure receipts).
- **Reviewer**:
  - Fresh `delegate_task(mode="async", isolation="shared", role="review", target={cross-family}, task=<read-only brief + review_sha + diff range + .refinery/review-checklist.md>)`.
  - Every re-review after `REWORK` is a brand-new `delegate_task` (never `t3_thread_send`).
- **Cancel & Steer**:
  - Never poll `task_status`. Cancel obsolete tasks via `task_cancel(taskId)`.
  - Never call `t3_thread_send` on a top-level thread without `t3_thread_read` in the same turn.
- **Forbidden**: Native subagents (`Agent`, `spawn_agent`, `invoke_subagent`) and T3-managed worktrees (`isolation: "worktree"`, `t3_worktree_handoff`).
- **Restart recovery**: On `server restart` notices only, call `task_status` once on in-flight `taskId`s and inspect `git log -1` in slots before re-dispatching.

## 4. ACP Fallback (When MCP Tools Are Absent but `T3_ACP_MCP_*` Is Set)
- Windows (PowerShell): `'{}' | & $env:T3_ACP_MCP_CALL orchestrator_capabilities -` (escape non-ASCII as `\uXXXX`).
- POSIX: `ELECTRON_RUN_AS_NODE=1 "$T3_ACP_MCP_NODE" ${T3_ACP_MCP_ENTRYPOINT:+"$T3_ACP_MCP_ENTRYPOINT"} acp-mcp-call orchestrator_capabilities '{}'`.
