# Harness Adapter: Codex CLI (Degraded)

## 1. Detection & Preflight (Priority 4)
- Match when native `spawn_agent` is present and neither T3 Code (`orchestrator_capabilities`) nor Paseo (`create_agent`) is present.
- **`.git` Write Probe**: Codex's `workspace-write` sandbox can mount `.git` read-only, causing writer commits to fail.
  1. During preflight, verify `<repo>`'s Git directory is writable by creating a fresh file in the directory printed by `git rev-parse --git-dir` and removes it — e.g. `cd "<repo>" && d=$(git rev-parse --git-dir) && p=$(mktemp "$d/.refinery-write-probe-XXXXXX") && rm -- "$p"`. If the probe fails, stop the run and instruct the user to adjust Codex sandbox write permissions (and `--add-dir <worktrees_dir>` if using sibling worktrees).
  2. Every writer also executes the Step 1 git-write probe in `.refinery/worker-envelope.md` inside its own sandbox before making edits. If blocked, stop and instruct the user to adjust Codex sandbox write permissions (and `--add-dir <worktrees_dir>` if using sibling worktrees).

## 2. Explicit Invocation & Concurrency Limits
- `agents/openai.yaml` sets `policy.allow_implicit_invocation: false` so Codex never triggers `refinery` accidentally.
- Codex multi-agent v2 enforces a concurrency cap (typically ≤4 active agents); keep active writers + reviewers within the host's cap and wait cleanly for completions.
- Ensure the user's invocation explicitly authorizes subagent delegation if Codex's session policy requires it.

## 3. Dispatch Signatures (`spawn_agent` v2)
- Codex v2 `spawn_agent` defaults to `fork_turns: "all"`, which leaks parent context and violates fresh-context review. Always pass `fork_turns: "none"` for writers and reviewers.
- Detect whether the active host exposes single-agent (`task_name`, `message`, `fork_turns: "none"`) or batch schema and pass explicit slot absolute paths in `message`.
- **Writer**: `spawn_agent(task_name="<T>-writer", fork_turns="none", message=<the writer brief path that flow.py start or fix printed>)`.
- **Independent Reviewer**: `spawn_agent(task_name="<T>-review-r<N>", fork_turns="none", message=<read-only guardrail + the review brief path that flow.py review printed + writer's concerns>)`.

For resume, follow [escalation.md §4](../escalation.md#4-restart).
