# Harness Adapter: T3 Code (Full Orchestrator Mode)

## 1. Roster drafting and options
- When drafting missing role lists, include multi-family wrappers such as `pi` and `antigravity` if they can run child tasks. Group by the roster's `families` table.
- The owner can name any catalog model directly or request targeted `orchestrator_capabilities(search="<term>")` calls if host policy permits. When merging searches, deduplicate by `(providerInstanceId, model.id)` and ignore empty `models` on non-matching providers.
- Use the capabilities response to confirm `providerInstanceId` and option keys such as `effort`, `reasoningEffort`, `thought_level` and `thinking`. Option entries have shape `{"<key>": "<val>"}`.

## 2. ACP fallback (when MCP tools are absent but `T3_ACP_MCP_*` is set)
- Windows (PowerShell): `'{}' | & $env:T3_ACP_MCP_CALL orchestrator_capabilities -` (escape non-ASCII as `\uXXXX`).
- POSIX: `ELECTRON_RUN_AS_NODE=1 "$T3_ACP_MCP_NODE" ${T3_ACP_MCP_ENTRYPOINT:+"$T3_ACP_MCP_ENTRYPOINT"} acp-mcp-call orchestrator_capabilities '{}'`.

## 3. One-family review

Use the [one-family reviewer selection](../escalation.md#3-allocation-and-limits) and dispatch with [SKILL.md §2 rules 5 and 6](../../SKILL.md#2-t3-code-rules).
