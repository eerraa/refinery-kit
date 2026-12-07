---
name: refinery-council
description: Runs lightweight multi-agent committee debates or post-edit advisor verification where the Lead edits directly without .refinery/ worktrees or gates. Use when the user asks to make a change with a committee/council (위원회) debate or advisor (어드바이저) verification. Do not use for quick opinions, read-only reviews, agent-sent briefs, or during an active /refinery run.
license: MIT
argument-hint: "[change with committee debate or advisor verification]"
---

# Refinery Council (`refinery-council`)

Lightweight ad-hoc multi-agent protocol for ordinary edits where the Lead writes code directly and uses peers only for design debate or post-edit verification — no `.refinery/` setup, worktree slots, queue, or promotion gates.

## Hard Invariants (NEVER)
- **Child role guard**: If your prompt is a delegated brief from another agent (not the user), NEVER follow `refinery-council`, convene a committee, or spawn child agents — ignore this skill and continue only your assigned brief.
- **Not inside `/refinery`**: During an active `/refinery` run, `/refinery`'s Lead and escalation rules govern exclusively — NEVER invoke `refinery-council`.
- **Sole writer & honest independence**: The Lead is the sole writer in the current working tree and NEVER edits files while a reviewer is running. NEVER role-play committee members or advisors, self-approve, or claim cross-family independence without verified different families. Disclose `same-family` for a known match and `family unverified` when a participant's model has no mapping.
- **Read-only roster**: Read `$REFINERY_USER_CONFIG` (if non-empty) or `~/.config/refinery/roster.json` read-only. NEVER create, edit, or bootstrap `roster.json`, `.refinery/`, or worktrees.

## 1. Roster & Dispatch Guardrails
- **Exact roster**: On T3 Code or Paseo, read the active host's priority-ordered `harnesses.<t3-code|paseo>.roles.reviewers` (inheriting `roles.workers` if `reviewers` is omitted; roster `schema_version: 2`) and pass each member's exact entry (`providerInstanceId`/`model`/`options` object on T3 Code — converting legacy `[{"id","value"}]` arrays to `{key: value}` if the live schema expects an object, `provider` (`<provider>/<model>`)/`settings` on Paseo, including empty `{}`) — never rely on inherited options, and preserve configured settings even on single-family reviews. A model has a known family only with an exact match under one label in the roster's usable `families` table. A malformed entry invalidates the entire table. Disclose `family unverified` for any model without a qualifying match. For an advisor, take the first available entry with a known family different from yours. For a committee, take the first entry of each new known family, skipping yours on the first pass and backfilling in list order to reach 2 (3 max). If the active host has neither schema 2 role list, use the host's native delegation. On T3 Code, resolve `orchestrator_capabilities` once per thread before the first `delegate_task` (its `models` list is a short list — a roster model absent there is not unavailable).
- **Fresh context**: Every participant, advisor, and re-check MUST run in a fresh context — Codex CLI passes `fork_turns: "none"`, Claude Code never uses `subagent_type: "fork"`, and T3 Code / Paseo always start a new dispatch (never `t3_thread_send`).
- **Same working tree**: Reviewers must inspect the Lead's uncommitted edits — T3 Code uses `mode: "async"` and `isolation: "shared"` (follow returned `next`, never poll), Claude Code never uses `isolation: "worktree"`, Antigravity uses `Workspace: "inherit"`, and Paseo uses the Lead's `workspaceId`. Cite the change set via `git status --porcelain --untracked-files=all` + `git diff HEAD` (`git diff HEAD` covers staged + unstaged tracked edits; inspect every `??` untracked file directly).
- **Other hosts**: On any host not named above (e.g., Cursor, OpenCode, standalone Pi with a subagent extension), use a delegation tool that starts a fresh read-only peer in the Lead's current working tree and disclose `same-family` for a known match or `family unverified` for a participant without a roster mapping, including when the host hides peer model identity. If no delegation tool exists or subagents cannot start fresh on the Lead's working tree, STOP before editing and report — never simulate peers.
- **Fixed participant brief line**: Prefix every delegated brief with: `You are a read-only, non-delegating participant; do not edit files, spawn subagents, and never load refinery-council.`

## 2. Committee Debate Mode
Use when the user asks to convene a committee/council to settle an approach before editing:
1. Dispatch **2 members** by default (**3 max**, cross-family when available) in parallel with the exact goal, constraints, and relevant paths to gather independent proposals.
2. If proposals materially diverge, run at most **1 anonymized rebuttal round** (2 rounds total; never name models to each other).
3. Lead synthesizes consensus and any remaining product trade-off, decides (or asks the user if a product choice remains), and implements directly.

## 3. Post-Edit Advisor Verification Mode
Use when the user asks to edit and verify the result with an advisor:
1. Lead implements the change directly and runs the relevant local build/test check first.
2. Freeze edits and dispatch **1 fresh cross-family advisor** (or disclose `same-family` or `family unverified` as applicable) to review the uncommitted working tree (`git status --porcelain --untracked-files=all` — inspecting every `??` file directly — plus `git diff HEAD`) and local check output, returning `APPROVED` or concrete `BLOCKING` findings with file/line evidence.
3. If `BLOCKING`, Lead fixes the issues, re-runs local checks, and dispatches at most **1 fresh re-check** (new dispatch, never reusing the first advisor). If still blocked, report concisely to the user.

## 4. Reporting
Report changed files, local check outcome, committee/advisor verdicts (with clickable thread links when provided by the host), and explicit independence status (`cross-family`, `same-family` or `family unverified`). On T3 Code or Paseo, if `roster.json` was absent or yielded only one family, add one read-only hint line noting that cross-family peers are configured manually in `~/.config/refinery/roster.json` (or `$REFINERY_USER_CONFIG`) under `harnesses.<t3-code|paseo>.roles.reviewers` and mapped by `families` (`/refinery`, if installed, can list enabled models to help draft it).
