# Escalation (`refinery`)

## 1. What stops a change
- A second review that does not approve stops the change; there is no third round.
- Run `flow.py stop C --reason TEXT` when the writer returns `BLOCKED`, the contract proves wrong, no eligible reviewer is left, `flow.py land` refuses a conflict, or the model that `start`, `fix` or `review` recorded cannot run (never dispatch another model under that record).
- A stopped change accepts only `next`: plan the remaining work as a new change with a new id (for a `land` conflict, based on the target's new head).

## 2. What goes to the owner
Record only the owner's own decision: `cp.py "<state>" event USER_DECISION decision=APPROVE action=<action> <field> what="<the owner's words>"`.
- `promote-protected candidate_sha=<sha>`: promotion to a protected branch.
- `governance-change candidate_sha=<sha>`: a candidate that changes `.refinery/`, landed with `--allow-governance-change`.
- `contract-change contract_sha256=<sha>`: a new contract for a started change.
- `anchor-drift` or `recover-anchor` naming each new hash: private-mode governance changed or its anchor is lost; then `slots.py init` (`--recover-anchor` for recovery).
- Product choices and scope beyond a contract.

## 3. Restart
Before preparing a slot, run `flow.py next`, `cp.py "<state>" show` (leases) and `check.py --strict` (pending journal: `check.py --reconcile`), and submit commits writers made. Release a lease by hand: `slots.py release SLOT --reason TEXT` (flow change: `flow.py stop`). A new `RUN_START` keeps earlier reviews valid.
