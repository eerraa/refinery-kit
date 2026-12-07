# Harness Adapter: Paseo (`getpaseo/paseo` — Full Orchestrator Mode)

## 1. Detection & Prerequisites (Priority 2)
- Match when Paseo MCP tools (`create_agent` together with `get_agent_status` / `cancel_agent` / `list_workspaces`) are available and T3 `orchestrator_capabilities` is absent.
- **Prerequisites**:
  - Enable `daemon.mcp.injectIntoAgents` in Paseo daemon config so the Lead receives Paseo MCP tools.
  - Configure `paseoTools.disabledTools` (including `create_agent`) on writer/reviewer profiles so delegated children obey the Child Role Guard.
- Pin `harness="paseo"` and `lead_model="<provider/model>"` in `RUN_START`.

## 2. Roster & Cross-Family Enforcement
- Read `$REFINERY_USER_CONFIG` or, if unset or empty, `~/.config/refinery/roster.json` (see the [sample roster](../../assets/sample-roster.json), `schema_version: 2`) for `harnesses.paseo.roles` (`workers`/`reviewers`). Follow [escalation.md](../escalation.md) for writer/reviewer allocation, roster rules, waiting, fix-round switching, handovers and usage limits, and [SKILL.md §2 rule 4](../../SKILL.md#2-t3-code-rules) to draft an absent roster (never auto-pick roles).
- Every `create_agent` call requires an explicit `<provider>/<model>` pair (e.g., `p01/m01`, `p02/m02`); pass the same string to `flow.py` as `--model`.
- Look up the whole pair in the roster's `families` table. `flow.py review` and `cp.py` enforce Full-mode independence ([review.md](../review.md)). If Paseo has only one model family configured, stop and report the lack of a cross-family reviewer.

## 3. Manual Worktree Binding (No Unmanaged Paseo Worktrees)
- Do not ask Paseo to create unmanaged worktree workspaces that bypass `slots.py` and `QUEUE.json` leases.
- Bind each slot's pre-created manual worktree directory (the slot path that `flow.py start` prints) to a Paseo `workspaceId` (or explicit slot `cwd`), and pass that `workspaceId` + explicit absolute slot path in `initialPrompt`.

## 4. Dispatch, Notifications & Cancellation
- **Dispatch**:
  ```json
  {
    "title": "<change>: <role> (<slot>)",
    "provider": "<provider>/<model>",
    "workspaceId": "<slot-workspace-id>",
    "initialPrompt": "<the brief path that flow.py printed + absolute slot path (a review adds the read-only guardrail)>",
    "settings": {"thinkingOptionId": "<level>"},
    "notifyOnFinish": true
  }
  ```
- **In-session wakeups vs. external status checks**:
  - Inside an active Paseo Lead session, rely on `notifyOnFinish: true` completion wakeups — do **not** spin in tight polling loops.
  - Use `get_agent_status` only on completion wakeup, for external MCP client inspection, or on resume as [escalation.md §4](../escalation.md#4-restart) directs (once per awaited handle).
- **Cancellation**: Cancel obsolete runs with `cancel_agent`.
- **Fresh Reviews**: Always launch a new read-only `create_agent` with the read-only guardrail (`Do not edit, create, or delete files...`), the review brief path, `.refinery/review-checklist.md` and the writer's concerns for each review and re-review; `flow.py review` records the dispatch with its `review_sha`.
