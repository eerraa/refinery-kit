# Escalation (`refinery`)

## 1. What stops a change
- A second review that does not approve stops the change; there is no third round.
- Run `flow.py stop C --reason TEXT` when the writer returns `BLOCKED`, the contract proves wrong, no eligible reviewer is left, or the model that `start`, `fix` or `review` recorded cannot run (never dispatch another model under that record).
- A stopped change accepts only `next`: plan the remaining work as a new change with a new id.

## 2. What goes to the owner
Record only the owner's own decision: `cp.py "<state>" event USER_DECISION decision=APPROVE action=<action> <field> what="<the owner's words>"`.
- `promote-protected candidate_sha=<sha>`: promotion to a protected branch.
- `governance-change candidate_sha=<sha>`: a candidate that changes `.refinery/`, landed with `--allow-governance-change`.
- `contract-change contract_sha256=<sha>`: a new contract for a started change.
- `rework-past-cap ticket=<T>`: each rework unit past two (a writer dispatch after the ticket's first receipt, or a review of a commit under `REWORK`); only hand-dispatched tickets get there.
- `anchor-drift` or `recover-anchor` naming each new hash: private-mode governance changed or its anchor is lost; then `slots.py init` (`--recover-anchor` for recovery).
- Product choices and scope beyond a contract.

## 3. Hand-driven wave path
For merges that `flow.py land` refuses (conflicts, `generated_globs` paths), with `<W>` a new wave ticket, `<head>` the target's head and `C1=<sha1>,...` the READY changes with their last submitted commits:
1. `slots.py prepare staging --base <head> --ticket <W> --reserve`, then `cp.py "<state>" event DISPATCH ticket=<W> task_id=<W>-w1 role=implementation model="<m>" slot=staging`.
2. Dispatch a writer that merges each approved commit there with `git merge --no-ff`, resolves conflicts, regenerates the `generated_globs` files once and commits `<wave>`; record `slots.py receipt staging --task-id <W>-w1 --worker-sha <wave>`.
3. Dispatch a fresh reviewer (on Full hosts of another family than the writer's) for `<wave>` and record the `cp.py` events `DISPATCH ticket=<W> task_id=<W>-r1 role=review model="<m>" slot=staging-readonly review_sha=<wave>`, `RECEIPT ticket=<W> task_id=<W>-r1 status=<verdict>` and `REVIEW ticket=<W> task_id=<W>-r1 candidate_sha=<wave> verdict=<verdict>`.
4. After `APPROVED`: `slots.py gate --candidate <wave> --base <head> --tickets C1=<sha1>,...`, then `slots.py promote --candidate <wave> --expected-head <head> --tickets C1=<sha1>,... --wave-ticket <W>`.
5. `flow.py land C1 ...` (same `--target`) records the changes as PROMOTED.

## 4. Restart
Before preparing a slot, run `flow.py next`, `cp.py "<state>" show` (leases) and `check.py --strict` (pending journal: `check.py --reconcile`), and submit commits writers made. Release a lease by hand: `slots.py release SLOT --reason TEXT` (flow change: `flow.py stop`). A new `RUN_START` keeps earlier reviews valid.
