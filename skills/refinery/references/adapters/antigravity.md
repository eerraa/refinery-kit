# Harness Adapter: Antigravity Standalone (Degraded Single-Family Mode)

> **CRITICAL BOUNDARY**: Use this adapter **ONLY** when running standalone Antigravity **outside** T3 Code (`orchestrator_capabilities` is absent). When running Antigravity **inside** T3 Code, Priority 1 (T3 Code) wins and `invoke_subagent` is strictly forbidden.
>
> **Degraded Mode Disclosure**: Standalone Antigravity runs within a single model family (`family_independent=false`). Lead MUST disclose degraded single-family review at `RUN_START` and final close, NEVER use Lead fast-path, NEVER self-approve, and ALWAYS dispatch a fresh read-only reviewer subagent.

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
  - `TypeName: "self"`, `Workspace: "inherit"`, `Role: "Slot Worker (<slot>)"`, `Prompt`: explicit slot absolute path, `base_sha`, `owned_paths`, and `.refinery/worker-envelope.md` (including Step 1 git-write probe & Child Role Guard).
- **Independent Reviewer** (mandatory for EVERY ticket):
  - `TypeName: "research"` *(read-only sandbox, no edits)*, `Workspace: "inherit"`, `Role: "Independent Reviewer (<ticket>)"`, `Prompt`: acceptance criteria, `git diff <base>..<worker_sha>` inside the slot path, and `.refinery/review-checklist.md`.
- **Cancellation**: Cancel unneeded or superseded subagents via `manage_subagents(Action="kill", ConversationIds=[...])`.
- `cp.py` enforces `family_independent=false`, distinct reviewer `task_id`, `review_sha == candidate_sha`, and one verdict per review task.
