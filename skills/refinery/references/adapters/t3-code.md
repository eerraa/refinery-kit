# Harness Adapter: T3 Code (Full Orchestrator Mode)

Follow [SKILL.md §2 (`task_cancel`, `t3_thread_read` and other T3 rules)](../../SKILL.md#2-t3-code-rules) and [escalation.md](../escalation.md).

## 1. Detection (Priority 1 — Fail-Closed)
- `orchestrator_capabilities` can load via deferred `tool_search`. The ACP fallback signal is `T3_ACP_MCP_CALL` on Windows or `T3_ACP_MCP_NODE` on POSIX.
- `delegate_task` also appears on other hosts such as Hermes.
- Pin `harness="t3-code"` and `lead_model="<model-id>"` in `RUN_START`.

## 2. Roster drafting and options
- When drafting missing role lists, include multi-family wrappers such as `pi` and `antigravity` if they can run child tasks. Group strictly by model-ID family. Pi's `default` is an example of an ineligible unknown family.
- The owner can name any catalog model directly or request targeted `orchestrator_capabilities(search="<term>")` calls if host policy permits. When merging searches, deduplicate by `(providerInstanceId, model.id)` and ignore empty `models` on non-matching providers.
- Use the capabilities response to confirm `providerInstanceId` and option keys such as `effort`, `reasoningEffort`, `thought_level` and `thinking`. Option entries have shape `{"<key>": "<val>"}`.

## 3. Dispatch call shapes
- **Writer** `delegate_task(mode="async", isolation="shared", role="implementation", target={providerInstanceId, model, options}, task=<writer brief path>)`.
- **Reviewer** `delegate_task(mode="async", isolation="shared", role="review", target={providerInstanceId, model, options}, task=<review brief path + .refinery/review-checklist.md + writer concerns>)`.
- `delegate_task` accepts no `cwd`. The writer brief gives the slot's absolute path, branch, base commit and `.refinery/worker-envelope.md` if present.

## 4. ACP fallback (when MCP tools are absent but `T3_ACP_MCP_*` is set)
- Windows (PowerShell): `'{}' | & $env:T3_ACP_MCP_CALL orchestrator_capabilities -` (escape non-ASCII as `\uXXXX`).
- POSIX: `ELECTRON_RUN_AS_NODE=1 "$T3_ACP_MCP_NODE" ${T3_ACP_MCP_ENTRYPOINT:+"$T3_ACP_MCP_ENTRYPOINT"} acp-mcp-call orchestrator_capabilities '{}'`.
