# Escalation (`refinery`)

## 1. What stops a change
- A non-approving second review stops the change; no third round.
- Run `flow.py stop C --reason TEXT` when the writer returns `BLOCKED`, the contract proves wrong, `flow.py land` refuses a conflict, no eligible reviewer is left (on a Full host, no roster reviewer's family differs from every writer family; one that cannot run yet waits, §3), or a recorded `start`/`fix`/`review` model cannot run and cannot be awaited (never dispatch another model under that record).
- A stopped change accepts only `next`: re-plan under a new id (for a `land` conflict, on target's new head).

## 2. What goes to the owner
Record only the owner's own decision: `cp.py "<state>" event USER_DECISION decision=APPROVE action=<action> <field> what="<the owner's words>"`.
- `promote-protected candidate_sha=<sha>`: promotion to a protected branch.
- `governance-change candidate_sha=<sha>`: a candidate changing `.refinery/`, landed with `--allow-governance-change`.
- `contract-change contract_sha256=<sha>`: a contract change after `start` (other than writer-added criteria or tests while `BUILDING` before the first `submit`).
- Product choices and scope beyond a contract.

## 3. Allocation and limits
- **Roster (Full hosts)**: Writers come in roster priority and must leave an eligible reviewer. Put in `reviewers` only models whose reviews have been checked, keeping at least two families there.
- **Reviewer unavailable (Full hosts)**: When the first reviewer cannot run, a `SUBMITTED` change whose writer families all differ from the next reviewer's family goes to it; any other waits in `SUBMITTED` (waiting costs only time).
- **Writer unavailable before submit**: Submit a finished commit under its record; else `flow.py stop` and re-plan under a new id for the next writer, passing the stopped contract as a draft and no partial code.
- **Fix round**: Switch writer family only before dispatching `flow.py fix`, in start's slot and mode, and on Full hosts only with a reviewer whose family differs from both writer families; a `--self` writer never switches.
- **Lead handover & retries**: A Lead unable to continue hands over to a new session, recording a new `RUN_START`. A run ending on a usage limit or provider error is dispatched again once the limit lifts.

## 4. Restart
Run `check.py --strict`, then `check.py --reconcile` for torn ledger tails, leftover gate worktrees or pending promotions. Gates remove leftovers. Check `flow.py next` and `cp.py "<state>" show`. Submit writers' commits. Release unowned leases via `slots.py release SLOT --reason TEXT` (`flow.py stop`). `RUN_START` preserves reviews.
