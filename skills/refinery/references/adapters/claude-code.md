# Harness Adapter: Claude Code (Degraded Single-Family Mode)

> **Degraded Mode Disclosure**: Claude Code runs within a single model family (`family_independent=false`). Lead MUST disclose degraded single-family review at `RUN_START` and final close, NEVER self-approve, and ALWAYS dispatch a fresh non-forked read-only reviewer subagent.

## 1. Detection (Priority 3)
- Match when Claude Code's native `Agent` tool is present and neither T3 Code (`orchestrator_capabilities`) nor Paseo (`create_agent`) is present.
- Pin `harness="claude-code"` and `lead_model="<claude-model-id>"` in `RUN_START`.

## 2. Worktree & Extra-Directory Discipline
- **NEVER** pass `isolation: "worktree"` to `Agent` — unmanaged `.claude/worktrees/` bypass `slots.py` and `QUEUE.json` leases.
- `flow.py start` and `fix` prepare the manual slot and print the writer brief, which names the slot's exact absolute path; pass that brief in the `Agent` prompt.
- If `worktrees_dir` is a sibling directory (e.g., JS/TS repo with `<primary>/node_modules`), launch Claude Code with `--add-dir <worktrees_dir>` (or configure `permissions.additionalDirectories`).

## 3. Dispatch Signatures (Non-Forked Fresh Contexts)
- **Writer / Wave Integrator**:
  - Call `Agent` with a fresh non-forked general-purpose subagent (never fork the Lead conversation), `run_in_background: true` for parallel disjoint slots when supported, passing the writer brief path (it names the slot, branch, base commit and `.refinery/worker-envelope.md`). `flow.py start` and `fix` refuse the staging slot, so a wave integrator gets a brief the Lead writes with the staging slot's absolute path and branch, `<head>`, the approved commits to merge, the `generated_globs` to regenerate and `.refinery/worker-envelope.md` ([escalation.md](../escalation.md) §3).
- **Independent Reviewer** (mandatory for EVERY change):
  - Call `Agent` with **`subagent_type: "Plan"`** (read-only, non-forked fresh context, retains parent model reasoning capability — do not use search-oriented `Explore`).
  - Provide ONLY the review brief path that `flow.py review` printed and `.refinery/review-checklist.md` (zero author reasoning history).
  - `flow.py review` records `review_sha`; the review chain records `family_independent=false` and accepts one verdict per review task.
- **Re-reviews**: Launch a brand-new `Agent(subagent_type="Plan")` with the second review brief (it lists the failed ids and blocking findings and the difference to read).
