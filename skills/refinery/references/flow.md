# Flow driver (`flow.py`)

`scripts/flow.py [--repo R] [--primary P] VERB ...` drives changes from a fixed contract to the target branch. Record `RUN_START` first; keep input files outside the checkout.

## Contract

UTF-8 JSON, at most 64 KB, with exactly: `change` (the ledger `ticket`; letters, digits, `._-`), `goal` (text), `scope` (non-empty list of globs), `criteria` (non-empty list of `{"id", "by", "text"}` with unique ids (`F` plus digits, either case, reserved for findings), `by` being `check` or `review`, at least one `review`), `tests` and optionally `invariants` (one-line texts, may be empty). Anything else is refused.

## Verbs

- `plan FILE`: stores `<state>/contracts/<change>.json`, records `DECISION` with `contract_sha256`. After `start`, a new contract needs `USER_DECISION decision=APPROVE action=contract-change contract_sha256=<sha>`.
- `start CHANGE --slot S --base REF (--model M | --self) [--task-id T]`: `slots.py prepare S --base REF --ticket CHANGE --reserve` on a worker slot, writer `DISPATCH` (task `<change>-w1`), brief in `<state>/briefs/`; prints task id, brief and slot paths.
- `submit CHANGE --sha SHA`: every `slots.py receipt` check, then: paths changed since the `start` base match `scope`; each `tests` text occurs in a file of SHA; the trusted `checks.fast_cmd` exits 0 in the slot (gate environment, timeout, heavy lock; log in `<state>/logs/`) without changing tracked files or HEAD. Pass: `READY` receipt, lease released. Failure: exit 1, `FAIL` lines, log tail on a fast-check failure, no ledger row or lease change.
- `review CHANGE --model M [--task-id T]`: read-only review `DISPATCH` and brief; the first asks every `review` criterion, the second the failed criteria and blocking findings by F id (`pass` closes one); its brief gives the diff from the first reviewed commit. Briefs ask for findings only when, on default git and tool configuration with the Lead's input and trusted config and hooks behaving, the reviewed commits give a wrong outcome breaking a criterion or invariant (otherwise a note), then list the invariants or `none stated`. Full hosts require a known reviewer family that differs from every writer family of the change, in every round.
- `verdict CHANGE --file F [--rule ID=pass:REASON | --rule ID=fail:REASON]... [--dismiss Fn:REASON]...`: reads `{"review_sha", "answers": [{"id", "answer", "evidence"}], "findings": [{"location", "trigger", "consequence"}], "notes": [text]}` (`findings` optional) for the submitted commit: each asked id once, no others; `pass`, `fail` or `uncertain`; evidence for `fail` and `uncertain`; a rule for each `uncertain` and nothing else; reasons need a non-space character. Findings are F1, F2, ... in file order (numbering continues across the change's reviews); `--dismiss` names one. Stores file, rulings, findings and dismissals in `<state>/verdicts/`, `rulings/`, `findings/`; records review `RECEIPT` and `REVIEW` (failed ids, blocking findings): `APPROVED` if every asked id passes after rulings and no finding stays undismissed, else `REWORK`; notes never count. Needs `.gate.lock` free.
- `fix CHANGE --slot S (--model M | --self) [--task-id T]`: in the `start`'s mode, re-reserves that slot at the submitted commit on its branch (task `<change>-w2`); the brief lists failed criteria with evidence and rulings, and blocking findings.
- `stop CHANGE --reason TEXT`: for a live or READY change, records `BLOCKED`, releases the change's `IN_PROGRESS` lease; waits for a running `land`.
- `charter FILE`: stores UTF-8 text (at most 16 KB) as `<state>/charter.md`; records `DECISION` with `charter_sha256`.
- `rule TEXT [--change CHANGE]`: records a one-line ruling (at most 300 characters) as `DECISION`; a named change must be live or READY.
- `next [CHANGE] [--all]`: writes nothing; per contract: state, next verb and awaited task, minutes in state and since `start`, builds, reviews. Without CHANGE: on stderr first the charter's path and first 12 lines (or `charter: none`) and the last five rulings; no PROMOTED or STOPPED change unless `--all`.
- `report`: writes nothing; per change: minutes from first `start` to READY and PROMOTED, builds, reviews, fix round, state; totals: changes, model runs (not `--self` builds), median minutes to READY, approved at first review.

## `--self`

The Lead writes: `DISPATCH` records the latest `RUN_START` `lead_model` (so the Lead's family is a writer's) and `self: true`; no brief (start prints the contract path, fix the brief's lines). A `--self` start or fix binds the run (rows from the latest `RUN_START`) to its change: other changes' writer rounds are refused, and a `--self` round once the run holds one; record a new `RUN_START` in a fresh session.

## `land CHANGE... [--target B] [--dry-run] [--allow-governance-change]`

All changes READY. Candidate: the approved commit if one change descends from the target's head; else, for each approved commit in order, a merge commit of the running head (first parent) and that commit with the tree `git merge-tree --write-tree` gives, dated by the inputs so a rerun rebuilds them, writing no checkout, index or ref. Refused, landing nothing, on a conflict (paths printed) or a `generated_globs` path changed by a change or the target since the merge base (integration writer needed). Then `slots.py gate` (unless `promote --dry-run` accepts the stored result) and `slots.py promote` with the same candidate, head, ticket map and options; refusals pass through. Each promoted change gets a `DECISION` (`flow: land`); if `PROMOTE` rows already show all of them on the target, they are only recorded.

## States

PLANNED, BUILDING, SUBMITTED, REVIEWING, then READY, or REWORK, FIXING, SUBMITTED, REVIEWING, then READY or STOPPED; `stop` also stops; `land` makes READY PROMOTED. READY means the review chain is complete; the gate still decides. READY also accepts `land`, `rule` and `stop`; PROMOTED and STOPPED accept only `next`. A verb out of state is refused: `refused: <change> is <STATE>; allowed: <verb>`. Only rows these verbs write (marked `flow`) move the state.
