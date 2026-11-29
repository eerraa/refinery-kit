# Harness Adapter: Claude Code (Degraded Single-Family Mode)

> **Degraded Mode Disclosure**: Claude Code runs within a single model family (`family_independent=false`). Lead MUST disclose degraded single-family review at `RUN_START` and final close, NEVER use Lead fast-path, NEVER self-approve, and ALWAYS dispatch a fresh non-forked read-only reviewer subagent.

## 1. Detection (Priority 3)
- Match when Claude Code's native `Agent` tool is present and neither T3 Code (`orchestrator_capabilities`) nor Paseo (`create_agent`) is present.
- Pin `harness="claude-code"` and `lead_model="<claude-model-id>"` in `RUN_START`.

## 2. Worktree & Extra-Directory Discipline
- **NEVER** pass `isolation: "worktree"` to `Agent` — unmanaged `.claude/worktrees/` bypass `slots.py` and `QUEUE.json` leases.
- Always prepare manual slots via `slots.py prepare <slot> --base <sha> --ticket <id> --reserve` first, then pass the slot's exact absolute path in the `Agent` prompt.
- If `worktrees_dir` is a sibling directory (e.g., JS/TS repo with `<primary>/node_modules`), launch Claude Code with `--add-dir <worktrees_dir>` (or configure `permissions.additionalDirectories`).

## 3. Dispatch Signatures (Non-Forked Fresh Contexts)
- **Writer / Wave Integrator**:
  - Call `Agent` with a fresh non-forked general-purpose subagent (never fork the Lead conversation), `run_in_background: true` for parallel disjoint slots when supported, passing the exact slot path, `base_sha`, `owned_paths`, and `.refinery/worker-envelope.md`.
- **Independent Reviewer** (mandatory for EVERY ticket, regardless of diff size):
  - Call `Agent` with **`subagent_type: "Plan"`** (read-only, non-forked fresh context, retains parent model reasoning capability — do not use search-oriented `Explore`).
  - Provide ONLY the ticket acceptance criteria, `base_sha..worker_sha` diff command, slot absolute path, and `.refinery/review-checklist.md` (zero author reasoning history).
  - Record `review_sha=<worker_sha>` on `DISPATCH`; `cp.py` enforces `family_independent=false`, distinct reviewer `task_id`, and single verdict per review task.
- **Re-reviews**: Launch a brand-new `Agent(subagent_type="Plan")` with prior finding IDs and `old_sha..new_sha`.
