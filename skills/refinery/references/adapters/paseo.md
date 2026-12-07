# Harness Adapter: Paseo (`getpaseo/paseo` — Full Orchestrator Mode)

## 1. Detection and prerequisites
- Match when Paseo MCP tools (`create_agent` with `get_agent_status` / `cancel_agent` / `list_workspaces`) are available and T3 `orchestrator_capabilities` is absent.
- Enable `daemon.mcp.injectIntoAgents` in the daemon config for the Lead's MCP tools.
- Configure `paseoTools.disabledTools` (including `create_agent`) on writer/reviewer profiles so delegated children obey the Child Role Guard.
- Pin `harness="paseo"` and `lead_model="<provider/model>"` in `RUN_START`.

## 2. Roster
- Read `$REFINERY_USER_CONFIG` or, if unset or empty, `~/.config/refinery/roster.json` (see the [sample roster](../../assets/sample-roster.json), `schema_version: 2`) for `harnesses.paseo.roles` (`workers`/`reviewers`). To draft a missing roster or role list, follow [SKILL.md §2 rule 4](../../SKILL.md#2-t3-code-rules).
- Every `create_agent` call requires an explicit `<provider>/<model>` pair; pass the same string to `flow.py` as `--model`.
- Look up the whole pair in the roster's `families` table. If Paseo has only one model family configured, stop and report the lack of a cross-family reviewer.

## 3. Manual slot binding
- Bind the prepared slot's printed path to a Paseo `workspaceId` (or explicit slot `cwd`). Pass that `workspaceId` and include the absolute slot path in `initialPrompt`.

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
- Inside an active Lead session, rely on `notifyOnFinish: true` wakeups. Avoid tight polling loops.
- Use `get_agent_status` only on completion wakeup, for external MCP client inspection, or on resume as [escalation.md §4](../escalation.md#4-restart) directs (once per awaited handle).
- **Cancellation**: Cancel obsolete runs with `cancel_agent`.
- For each review or re-review, launch a fresh `create_agent` with the read-only guardrail (`Do not edit, create, or delete files...`), review brief path and writer's concerns.
