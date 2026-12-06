# Harness Adapter: Antigravity Standalone (Degraded Single-Family Mode)

> **Host boundary**: Use this adapter only when running standalone Antigravity **outside** T3 Code (`orchestrator_capabilities` is absent). When running Antigravity **inside** T3 Code, Priority 1 (T3 Code) wins and `invoke_subagent` is strictly forbidden.
>
> **Degraded Mode Disclosure**: Standalone Antigravity runs within a single model family (`family_independent=false`). Lead must disclose degraded single-family review at `RUN_START` and final close, never self-approve, and always dispatch a fresh read-only reviewer subagent.

## 1. Detection & Discovery (Priority 5)
- Match when `invoke_subagent` is present and `orchestrator_capabilities` (including deferred lookup / ACP env) is absent and Paseo `create_agent` is absent.
- Antigravity discovers skills natively from `.agents/skills/*/SKILL.md` (or global `~/.gemini/config/`). Because Antigravity does not enforce `disable-model-invocation: true` in frontmatter, rely on the explicit-invocation `description` guard.
- Pin `harness="antigravity"` and `lead_model="<gemini-model-id>"` in `RUN_START`.

## 2. Workspace Isolation Discipline
- Always pass `Workspace: "inherit"` to `invoke_subagent` so subagents access the prepared manual Git worktree slots on disk without creating unmanaged `"branch"` or `"share"` workspaces that bypass `slots.py` and `QUEUE.json` leases.
- Do not use `run_workflow` for standard change orchestration (keeps lease/event synchronization simple and deterministic).

## 3. Dispatch & Cancellation Signatures
Follow [escalation.md](../escalation.md) for writer/reviewer allocation, unavailable runs, fix-round limits, handovers and retries (this host stays single-family with `family_independent=false`). Detect whether the host exposes single-subagent (`{TypeName, Role, Prompt, Workspace}`) or batch (`{Subagents: [...]}`) parameter schema:
- **Writer**:
  - `TypeName: "self"`, `Workspace: "inherit"`, `Role: "Slot Writer (<slot>)"`, `Prompt`: the writer brief path that `flow.py start` or `fix` printed (it names the slot's absolute path, branch, base commit and `.refinery/worker-envelope.md`, whose Step 1 git-write probe and Child Role Guard apply).
- **Independent Reviewer** (mandatory for every change):
  - `TypeName: "research"` *(read-only sandbox, no edits)*, `Workspace: "inherit"`, `Role: "Independent Reviewer (<change>)"`, `Prompt`: the review brief path that `flow.py review` printed, `.refinery/review-checklist.md` and the writer's concerns.
- **Cancellation**: Cancel unneeded or superseded subagents via `manage_subagents(Action="kill", ConversationIds=[...])`.
- The review chain records `family_independent=false` and requires a distinct reviewer `task_id`, `review_sha == candidate_sha`, and one verdict per review task.
