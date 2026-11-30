# Flow driver (`flow.py`)

`scripts/flow.py [--repo R] [--primary P] VERB ...` drives one change from a fixed contract to an approved commit. Record `RUN_START` first; keep input files outside the checkout.

## Contract

UTF-8 JSON, at most 64 KB, with exactly: `change` (the ledger `ticket`; letters, digits, `._-`), `goal` (text), `scope` (non-empty list of globs), `criteria` (non-empty list of `{"id", "by", "text"}` with unique ids (`F` plus digits, either case, reserved for findings), `by` being `check` or `review`, at least one `review`), `tests` (one-line texts, may be empty). Anything else is refused.

## Verbs

- `plan FILE`: stores `<state>/contracts/<change>.json`, adds the queue ticket if absent, records `DECISION` with `contract_sha256`. After `start`, a new contract needs `USER_DECISION decision=APPROVE action=contract-change contract_sha256=<sha>`.
- `start CHANGE --slot S --base REF --model M [--task-id T]`: `slots.py prepare S --base REF --ticket CHANGE --reserve` on a worker slot, writer `DISPATCH` (task `<change>-w1`), brief in `<state>/briefs/`; prints task id, brief and slot paths.
- `submit CHANGE --sha SHA`: every `slots.py receipt` check, then: paths changed since the `start` base match `scope`; each `tests` text occurs in a file of SHA; the trusted `checks.fast_cmd` exits 0 in the slot (gate environment, timeout, heavy lock; log in `<state>/logs/`) without changing tracked files or HEAD. Pass: `READY` receipt, lease released. Failure: exit 1, `FAIL` lines, log tail on a fast-check failure, no ledger row or lease change.
- `review CHANGE --model M [--task-id T]`: read-only review `DISPATCH` and brief; the first asks every `review` criterion, the second the failed criteria and blocking findings by F id (`pass` closes one); its brief gives the diff from the first reviewed commit. Full hosts refuse a reviewer whose family is unknown or a writer's.
- `verdict CHANGE --file F [--rule ID=pass:REASON | --rule ID=fail:REASON]... [--dismiss Fn:REASON]...`: reads `{"review_sha", "answers": [{"id", "answer", "evidence"}], "findings": [{"location", "trigger", "consequence"}], "notes": [text]}` (`findings` optional) for the submitted commit: each asked id once, no others; `pass`, `fail` or `uncertain`; evidence for `fail` and `uncertain`; a rule for each `uncertain` and nothing else; reasons need a non-space character. Findings are F1, F2, ... in file order (numbering continues across the change's reviews); `--dismiss` names one. Stores file, rulings, findings and dismissals in `<state>/verdicts/`, `rulings/`, `findings/`; records review `RECEIPT` and `REVIEW` (failed ids, blocking findings): `APPROVED` if every asked id passes after rulings and no finding stays undismissed, else `REWORK`; notes never count. Needs `.gate.lock` free.
- `fix CHANGE --slot S --model M [--task-id T]`: re-reserves the `start` slot at the submitted commit on its branch (task `<change>-w2`); the brief lists failed criteria with evidence and rulings, and blocking findings.
- `stop CHANGE --reason TEXT`: records `BLOCKED`, releases the change's `IN_PROGRESS` lease.
- `next [CHANGE]`: writes nothing; per contract: state, next verb and awaited task, minutes in state and since `start`, builds, reviews.

## States

PLANNED, BUILDING, SUBMITTED, REVIEWING, then READY, or REWORK, FIXING, SUBMITTED, REVIEWING, then READY or STOPPED; `stop` also stops. READY means the commit's review chain is complete; `slots.py gate` still decides on the trusted gate command. READY and STOPPED accept only `next`. A verb out of state is refused: `refused: <change> is <STATE>; allowed: <verb>`. Only rows these verbs write (marked `flow`) move the state.
