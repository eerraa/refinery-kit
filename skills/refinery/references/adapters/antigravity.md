# Harness Adapter: Antigravity Standalone (Degraded Single-Family Mode)

> **CRITICAL BOUNDARY**: Use this adapter **ONLY** when running standalone Antigravity **outside** T3 Code (`orchestrator_capabilities` is absent). When running Antigravity **inside** T3 Code, Priority 1 (T3 Code) wins and `invoke_subagent` is strictly forbidden.
>
> **Degraded Mode Disclosure**: Standalone Antigravity runs within a single model family (`family_independent=false`). Lead MUST disclose degraded single-family review at `RUN_START` and final close, NEVER self-approve, and ALWAYS dispatch a fresh read-only reviewer subagent.

## 1. Detection & Discovery (Priority 5)
- Match when `invoke_subagent` is present AND `orchestrator_capabilities` (including deferred lookup / ACP env) is absent AND Paseo `create_agent` is absent.
- Antigravity discovers skills natively from `.agents/skills/*/SKILL.md` (or global `~/.gemini/config/`). Because Antigravity does not enforce `disable-model-invocation: true` in frontmatter, rely on the explicit-invocation `description` guard.
- Pin `harness="antigravity"` and `lead_model="<gemini-model-id>"` in `RUN_START`.

## 2. Workspace Isolation Discipline
- **ALWAYS pass `Workspace: "inherit"`** to `invoke_subagent` so subagents access the prepared manual Git worktree slots on disk without creating unmanaged `"branch"` or `"share"` workspaces that bypass `slots.py` and `QUEUE.json` leases.
- Do **NOT** use `run_workflow` for standard ticket orchestration (keeps lease/event synchronization simple and deterministic).

## 3. Dispatch & Cancellation Signatures
Detect whether the host exposes single-subagent (`{TypeName, Role, Prompt, Workspace}`) or batch (`{Subagents: [...]}`) parameter schema:
- **Writer / Wave Integrator**:
  - `TypeName: "self"`, `Workspace: "inherit"`, `Role: "Slot Worker (<slot>)"`, `Prompt`: the writer brief path that `flow.py start` or `fix` printed (it names the slot's absolute path, branch, base commit and `.refinery/worker-envelope.md`, whose Step 1 git-write probe and Child Role Guard apply). `flow.py start` and `fix` refuse the staging slot, so a wave integrator's `Prompt` is a brief the Lead writes with the staging slot's absolute path and branch, `<head>`, the approved commits to merge, the `generated_globs` to regenerate and `.refinery/worker-envelope.md` ([escalation.md](../escalation.md) §3).
- **Independent Reviewer** (mandatory for EVERY change):
  - `TypeName: "research"` *(read-only sandbox, no edits)*, `Workspace: "inherit"`, `Role: "Independent Reviewer (<change>)"`, `Prompt`: the review brief path that `flow.py review` printed and `.refinery/review-checklist.md`.
- **Cancellation**: Cancel unneeded or superseded subagents via `manage_subagents(Action="kill", ConversationIds=[...])`.
- The review chain records `family_independent=false` and requires a distinct reviewer `task_id`, `review_sha == candidate_sha`, and one verdict per review task.
