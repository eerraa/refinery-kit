# Harness Adapter: Codex CLI (Degraded Single-Family Mode)

> **Degraded Mode Disclosure**: Codex CLI runs within a single model family (`family_independent=false`). Lead MUST disclose degraded single-family review at `RUN_START` and final close, NEVER self-approve, and ALWAYS dispatch a fresh non-forked read-only reviewer subagent.

## 1. Detection & Preflight (Priority 4)
- Match when Codex native `spawn_agent` tool is present and neither T3 Code (`orchestrator_capabilities`) nor Paseo (`create_agent`) is present.
- Pin `harness="codex-cli"` and `lead_model="<codex-model-id>"` in `RUN_START`.
- **Mandatory `.git` Write Probe**: Codex's `workspace-write` sandbox can mount `.git` read-only, causing worker commits to fail.
  1. During PREFLIGHT, verify `<repo>`'s Git directory is writable with a short shell probe that creates and removes a file in the directory printed by `git rev-parse --git-dir` — e.g. `cd "<repo>" && d=$(git rev-parse --git-dir) && p="$d/.refinery-write-probe-$$" && : > "$p" && rm "$p"`. If the probe fails, STOP the run and instruct the user to adjust Codex sandbox write permissions (and `--add-dir <worktrees_dir>` if using sibling worktrees).
  2. Every worker slot ALSO executes the Step 1 git-write probe in `.refinery/worker-envelope.md` inside its own sandbox before making edits. If blocked, STOP and instruct the user to adjust Codex sandbox write permissions (and `--add-dir <worktrees_dir>` if using sibling worktrees).

## 2. Explicit Invocation & Concurrency Limits
- `agents/openai.yaml` sets `policy.allow_implicit_invocation: false` so Codex never triggers `refinery` accidentally.
- Codex multi-agent v2 enforces a concurrency cap (typically ≤4 active agents); keep active writers + reviewers within the host's cap and wait cleanly for completions.
- Ensure the user's invocation explicitly authorizes subagent delegation if Codex's session policy requires it.

## 3. Dispatch Signatures (`spawn_agent` v2 — Mandatory `fork_turns: "none"`)
- **CRITICAL**: Codex v2 `spawn_agent` defaults to `fork_turns: "all"`, which leaks parent context and violates fresh-context review. **ALWAYS pass `fork_turns: "none"`** on both Writers and Reviewers!
- Detect whether the active host exposes single-agent (`task_name`, `message`, `fork_turns: "none"`) or batch schema and pass explicit slot absolute paths in `message`.
- **Writer / Wave Integrator**: `spawn_agent(task_name="<T>-writer", fork_turns="none", message=<the writer brief path that flow.py start or fix printed>)`; a wave integrator's `message` is a brief the Lead writes with the staging slot's absolute path and branch, `<head>`, the approved commits to merge, the `generated_globs` to regenerate and `.refinery/worker-envelope.md` ([escalation.md](../escalation.md) §3), because `flow.py start` and `fix` refuse the staging slot.
- **Independent Reviewer** (mandatory for EVERY change): `spawn_agent(task_name="<T>-review-r<N>", fork_turns="none", message=<read-only guardrail + the review brief path that flow.py review printed + .refinery/review-checklist.md>)`.
- The review chain records `family_independent=false` and requires a distinct reviewer `task_id`, `review_sha == candidate_sha`, and one verdict per review task.
