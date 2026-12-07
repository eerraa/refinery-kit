# Escalation (`refinery`)

## 1. What stops a change
- A non-approving second review stops the change. On any host, run `flow.py stop C --reason TEXT` for writer `BLOCKED`, wrong contracts, land conflicts or no eligible reviewer.
- Full hosts need a known-family roster reviewer (`families`) independent of every writer family. See [Degraded eligibility](review.md#4-independence). Await temporarily unavailable eligible reviewers.
- Never dispatch another model under a recorded `start`, `fix` or `review`. If its model cannot run and cannot be awaited, run `stop` after confirmed end or cancellation (§4).
- [Re-plan after any stop](flow.md#states), using the target's new head after land conflicts.

## 2. What goes to the owner
Record only the owner's decisions with `cp.py "<state>" event USER_DECISION decision=APPROVE action=<action> <field> what="<the owner's words>"`.
- `promote-protected candidate_sha=<sha>` for protected promotions.
- `governance-change candidate_sha=<sha>` for `.refinery/` changes. Land with `--allow-governance-change`.
- Contract changes requiring approval (`plan` prints the command), product choices and extra scope.

## 3. Allocation and limits
- **Roster (Full hosts)**: Follow roster priority, leaving an eligible reviewer. Use only `reviewers` with checked reviews, spanning at least two families.
- **Review (Full hosts)**: In `SUBMITTED`, take the first available [eligible reviewer](#1-what-stops-a-change). In `REVIEWING`, recover, await or retry the recorded review and model (§4).
- **Writer unavailable**: Follow §4 before stopping. Draft from the stopped contract without partial code. [Re-plan](#1-what-stops-a-change) for the next writer in roster order.
- **Fix**: Keep start's slot and mode. Before recording `fix`, optionally use the next available same-family writer in roster order. On Full hosts another family requires a reviewer independent of both writer families. Wait if neither is available (e.g., the other of two families reviews). Keep the recorded `fix` model. A `--self` writer never switches.
- **Handover**: The Lead hands over to a new session (`RUN_START`) when unable to continue. Resume via §4 after usage limits or provider errors. Retry once available.

## 4. Restart
[Record each delegate's handle](flow.md#resuming-work). Resume with `flow.py next --direction`. Check status once per awaited handle (`task_status` on T3 Code). Skip `waits=-`.
- Check the writer lease's slot on resume and before redispatch, including `--self`. Submit a finished commit under its record instead. Recover and record finished verdicts.
- Missing, `-` or unknown handle: record findings with `flow.py rule`, retain leases and await confirmed end or cancellation.
- Retry only after confirmed end without answer. Record `handle=-`, then dispatch under the same record and model.

`RUN_START` preserves earlier reviews.
