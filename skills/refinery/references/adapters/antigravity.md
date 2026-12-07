# Harness Adapter: Antigravity Standalone (Degraded)

## 1. Detection & Discovery (Priority 5)
- Match when `invoke_subagent` is present and `orchestrator_capabilities` (including deferred lookup / ACP env) is absent and Paseo `create_agent` is absent.
- Antigravity discovers skills natively from `.agents/skills/*/SKILL.md` (or global `~/.gemini/config/`). Because Antigravity does not enforce `disable-model-invocation: true` in frontmatter, rely on the explicit-invocation `description` guard.

## 2. Workspace Isolation Discipline
- Always pass `Workspace: "inherit"` to `invoke_subagent` so subagents access the prepared manual Git worktree slots on disk without creating unmanaged `"branch"` or `"share"` workspaces that bypass `slots.py` and `QUEUE.json` leases.
- Do not use `run_workflow` for standard change orchestration (keeps lease/event synchronization simple and deterministic).

## 3. Dispatch & Cancellation Signatures
Detect whether the host exposes single-subagent (`{TypeName, Role, Prompt, Workspace}`) or batch (`{Subagents: [...]}`) parameter schema:
- **Writer**:
  - `TypeName: "self"`, `Workspace: "inherit"`, `Role: "Slot Writer (<slot>)"`, `Prompt`: the writer brief path that `flow.py start` or `fix` printed.
- **Independent Reviewer**:
  - `TypeName: "research"` *(read-only sandbox, no edits)*, `Workspace: "inherit"`, `Role: "Independent Reviewer (<change>)"`, `Prompt`: the review brief path that `flow.py review` printed and the writer's concerns.
- **Cancellation**: Cancel unneeded or superseded subagents via `manage_subagents(Action="kill", ConversationIds=[...])`.

For resume, follow [escalation.md §4](../escalation.md#4-restart).
