# Harness Adapter: Paseo (`getpaseo/paseo` — Full Orchestrator Mode)

## 1. Detection & Prerequisites (Priority 2)
- Match when Paseo MCP tools (`create_agent` together with `get_agent_status` / `cancel_agent` / `list_workspaces`) are available and T3 `orchestrator_capabilities` is absent.
- **Prerequisites**:
  - Enable `daemon.mcp.injectIntoAgents` in Paseo daemon config so the Lead receives Paseo MCP tools.
  - Configure `paseoTools.disabledTools` (including `create_agent`) on worker/reviewer profiles so delegated children obey the Child Role Guard.
- Pin `harness="paseo"` and `lead_model="<provider/model>"` in `RUN_START`.

## 2. Roster & Cross-Family Enforcement
- Read `~/.config/refinery/roster.json` (`$REFINERY_USER_CONFIG`, see `assets/sample-roster.json`, roster `schema_version: 2`) for `harnesses.paseo.roles` (`workers`/`reviewers`) and select or draft on absence per [SKILL.md §2 rules 2–4](../../SKILL.md) (never auto-pick roles).
- Every `create_agent` call requires an explicit `<provider>/<model>` pair (e.g., `codex/gpt-pro`, `claude/opus`); pass the same string to `flow.py` as `--model`.
- `cp.py` infers model family strictly from the model ID and requires `author_family != reviewer_family` (`family_independent=true`) for Full mode promotion. If Paseo has only one model family configured, STOP and report rather than faking cross-family approval.

## 3. Manual Worktree Binding (No Unmanaged Paseo Worktrees)
- Do **NOT** ask Paseo to create unmanaged worktree workspaces that bypass `slots.py` and `QUEUE.json` leases.
- Bind each slot's pre-created manual worktree directory (the slot path that `flow.py start` prints, or `<worktrees_dir>/staging` for a wave integrator, whose slot `slots.py prepare` reserves) to a Paseo `workspaceId` (or explicit slot `cwd`), and pass that `workspaceId` + explicit absolute slot path in `initialPrompt`.

## 4. Dispatch, Notifications & Cancellation
- **Dispatch**:
  ```json
  {
    "title": "<ticket>: <role> (<slot>)",
    "provider": "<provider>/<model>",
    "workspaceId": "<slot-workspace-id>",
    "initialPrompt": "<the brief path that flow.py printed, or for a wave integrator a brief the Lead writes (escalation.md §3), + absolute slot path (a review adds the read-only guardrail)>",
    "settings": {"thinkingOptionId": "<level>"},
    "notifyOnFinish": true
  }
  ```
- **In-session wakeups vs. external status checks**:
  - Inside an active Paseo Lead session, rely on `notifyOnFinish: true` completion wakeups — do **not** spin in tight polling loops.
  - Use `get_agent_status` strictly on wakeup, restart recovery, or external MCP client inspection.
- **Cancellation**: Cancel obsolete runs with `cancel_agent`.
- **Fresh Reviews**: Always launch a new read-only `create_agent` with the read-only guardrail (`Do NOT edit, create, or delete files...`) and the review brief path for each review and re-review; `flow.py review` records the dispatch with its `review_sha`.
