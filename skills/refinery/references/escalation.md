# Escalation (`refinery`)

## 1. What stops a change
- A non-approving second review stops the change; no third round.
- Run `flow.py stop C --reason TEXT` when the writer returns `BLOCKED`, the contract proves wrong, `flow.py land` refuses a conflict, no cross-family reviewer exists in the roster, or a recorded `start`, `fix` or `review` model cannot run and cannot be awaited (never dispatch another model under that record).
- A stopped change accepts only `next`: plan remaining work under a new id (for a `land` conflict, on the target's new head).

## 2. What goes to the owner
Record only the owner's own decision: `cp.py "<state>" event USER_DECISION decision=APPROVE action=<action> <field> what="<the owner's words>"`.
- `promote-protected candidate_sha=<sha>`: promotion to a protected branch.
- `governance-change candidate_sha=<sha>`: a candidate changing `.refinery/`, landed with `--allow-governance-change`.
- `contract-change contract_sha256=<sha>`: a contract change after `start` (other than writer-added criteria or tests while `BUILDING` before the first `submit`).
- Product choices and scope beyond a contract.

## 3. Allocation and limits
- **Roster**: Writers come in roster priority and must leave an eligible reviewer. Put in `reviewers` only models whose reviews have been checked, and keep at least two families there.
- **Reviewer unavailable**: When the first reviewer cannot run, a `SUBMITTED` change whose writer families all differ from the next reviewer's family goes to that reviewer; any other change waits in `SUBMITTED`, and waiting costs only time.
- **Writer unavailable before submit**: Submit a finished commit under its record; otherwise `flow.py stop` the change and plan its work again under a new id for the next writer, passing the stopped contract as a draft and no partial code.
- **Fix round**: Switch to another writer family only before dispatching `flow.py fix`, in start's slot and mode, and only with a reviewer whose family differs from both writer families; a `--self` writer never switches.
- **Lead handover & retries**: A Lead that cannot go on hands over to a new session, which records a new `RUN_START`. A run that ended on a usage limit or provider error is dispatched again once the limit lifts.

## 4. Restart
Before preparing a slot, run `flow.py next`, `cp.py "<state>" show` (leases) and `check.py --strict` (pending journal: `check.py --reconcile`), and submit commits writers made. Release an unowned lease by hand: `slots.py release SLOT --reason TEXT` (flow change: `flow.py stop`). A new `RUN_START` keeps earlier reviews valid.
