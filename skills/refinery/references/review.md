# Independent Review Protocol (`refinery`)

Domain-neutral review procedure, materiality standard, and termination rules. Combine this protocol with the target repository's `.refinery/review-checklist.md`.

## 1. Materiality Standard (Blocking vs. Non-Blocking)
A blocking `REWORK` finding MUST include ALL four elements:
1. **Exact location**: file path and line range (or commit/symbol reference).
2. **Evidence & trigger**: concrete reachable execution path or supported configuration that triggers the defect.
3. **Consequence**: specific failure against bounded acceptance criteria, invariants, security, or `.refinery/review-checklist.md`.
4. **Defect `class`**: short kebab-case category (e.g., `race-condition`, `null-deref`, `schema-drift`, `test-gap`) for cap-2 same-class tracking.

Style preferences, speculative refactors, and unreachable synthetic contrivances are **non-blocking notes** and MUST NOT trigger `REWORK`.

## 2. Independence & Fresh-Context Rules
- **Full Orchestrator Mode (`t3-code`, `paseo`)**:
  - `author_family != reviewer_family` (inferred strictly from executed model IDs by `cp.py`). `slots.py promote` refuses `family_independent=false` on Full hosts.
  - **Lead fast-path** (`lead_fast_path:=true`) is permitted ONLY when ALL hold: Full host, `lead_family != author_family` (neither `unknown`), diff is small/mechanical (`<= ~250` lines), zero prior `REWORK` rounds, and zero files match `no_fast_path_globs`, `gate_definition_globs`, or `.refinery/**`.
- **Degraded Single-Family Mode (`claude-code`, `codex-cli`, `antigravity`)**:
  - **No Lead fast-path** regardless of diff size.
  - **No self-approval**: Reviewer MUST be a fresh-context read-only subagent distinct from both Lead and Writer (`task_id != author_task_id`).
  - `cp.py` deterministically records `family_independent=false` and refuses forged `true`.
- **Author attribution & `role=evidence`**:
  - The author of `(ticket, candidate_sha)` is the writer `DISPATCH`/`RECEIPT` chain for that SHA; if multiple writer receipts exist at the SHA, independence is checked against the union of their model families (including Lead fast-path).
  - Use `role=evidence` for check-only runs on an existing commit: it binds and releases a slot lease like a writer, commits nothing, and is never counted as an author or reviewer.
- **Single-verdict SHA binding**:
  - Every review `DISPATCH` records `review_sha=<candidate_sha>` and `role=review`.
  - Every new review `RECEIPT` must start with `status` in `APPROVED`, `REWORK`, `BLOCKED`, `CANCELLED`, or `FAILED` (and match the `DISPATCH`'s `review_sha` if provided); every review `task_id` emits at most ONE terminal `REVIEW` whose verdict equals its `RECEIPT` status token.
  - Valid review chains survive later `RUN_START` events across restarts; any later `REWORK` on `(ticket, candidate_sha)` in any run invalidates earlier `APPROVED` records for that SHA, and degraded approvals (`family_independent=false`) do not carry into a Full run.

## 3. Re-Review & Cap-2 Termination Rules
- **Re-review after `REWORK`**: Dispatch a **fresh** reviewer delegate (never reuse/message the old review thread) supplying prior finding IDs and the fix commit range (`old_sha..new_sha`). Audit only prior findings plus fix-induced regressions; do not re-run unchanged passing worker tests.
- **`REWORK` cap = 2**: Each ticket has a 2-unit rework budget; a unit is a writer `DISPATCH` after the ticket's first writer `RECEIPT` or a review `DISPATCH` of a SHA under `REWORK`. The count starts anew only when a candidate of this ticket is promoted (`PROMOTE`). `cp.py` refuses any unit beyond the budget. Split or re-plan first (see [escalation.md](escalation.md)), and give unrelated work a new ticket id; with explicit owner consent, record `event USER_DECISION ticket=<T> decision=APPROVE action=rework-past-cap what="<the owner's words>"` (one grant allows one unit).
- **Same-class 2-round rule**: If 2 consecutive review rounds each uncover a new instance of the same defect `class`, stop chasing endless parity — return to Lead to re-scope the acceptance criterion or redesign the shared abstraction.

## 4. Wave Merge Reviews (`staging`)
- Waves merge approved ticket SHAs strictly via `--no-ff` from `integration_head`.
- Clean 2-parent merges (where `git merge-tree --write-tree c^1 c^2` exits 0 and matches commit tree) need no duplicate review.
- Any wave containing conflict resolution, manual edits, or unverified generated-file commits requires an explicit fresh `REVIEW` targeting the exact wave commit SHA `W`.
