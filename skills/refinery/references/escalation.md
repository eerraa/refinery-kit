# Escalation (`refinery`)

## 1. What stops a change
- A non-approving second review stops the change.
- `flow.py stop C --reason TEXT` for writer `BLOCKED`, a wrong contract, a land conflict, when no eligible reviewer is left (Full hosts: no independent roster reviewer), or when the recorded model cannot run or be awaited (§3–4).
- Stopped changes only accept `next`. Re-plan under a new id and use the target's new head after conflicts.

## 2. What goes to the owner
Record only the owner's decisions with `cp.py "<state>" event USER_DECISION decision=APPROVE action=<action> <field> what="<the owner's words>"`.
- `promote-protected candidate_sha=<sha>` for protected promotions.
- `governance-change candidate_sha=<sha>` for `.refinery/` changes. Land with `--allow-governance-change`.
- `contract-change contract_sha256=<sha>` after `start`, except writer-added criteria or tests while `BUILDING` before `submit`.
- Product choices and scope beyond the contract.

## 3. Allocation and limits
- **Roster (Full hosts)**: Follow roster priority, leaving an eligible reviewer. Use `reviewers` whose reviews have been checked, spanning at least two families.
- **Reviewer unavailable (Full hosts)**: Use the next reviewer if independent of every writer. Otherwise the change waits in `SUBMITTED` (waiting costs only time).
- **Writer unavailable**: Submit a finished commit under its record. Follow §4 before stopping. Re-plan with the stopped contract as a draft and no partial code.
- **Fix round**: Keep start's slot and mode. Switch families only before dispatching `fix`. Full hosts need a reviewer independent of both writer families. A `--self` writer never switches.
- **Lead handover & retries**: The Lead hands over to a new session, recording `RUN_START`. On usage limit or provider error, follow §4 before retrying once the limit lifts.

## 4. Restart
[Record each delegate's handle](flow.md#resuming-work). On resume (new session, host restart, usage limit), run `flow.py next --direction`. Ask the host once per handle for status (`task_status` on T3 Code). Skip `waits=-`.
- Read finished answers. Submit READY commits or record verdicts.
- Retry only if the host confirms the task ended without an answer. Record `handle=-` before dispatching under the same record and model.
- Host status unavailable (missing, `-` or unknown handle): check the slot's last commit and record findings with `flow.py rule`. Submit a finished writer commit under its record. Otherwise keep any lease and wait. Stop only after confirmed end or cancellation.
- `--self` (`self: true`): inspect its slot and submit a finished commit under its record.

A new `RUN_START` keeps earlier reviews valid.
