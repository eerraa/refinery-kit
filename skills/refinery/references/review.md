# Review (`refinery`)

Give the reviewer the brief, `.refinery/review-checklist.md` (blocks only via a criterion or invariant) and writer `concerns`.

## 1. Blocking standard
A finding blocks only on default git/tool config with Lead input and trusted config/hooks behaving, when reviewed commits cause a wrong outcome the base commit does not already give, breaking a criterion or invariant (`location`, `trigger`, `consequence`). A defect the base already has is a note; unusual config, misbehaving trusted parts, extra tests, wording and style never block.

## 2. Answers, findings and rulings
- Answer each asked id once (`pass`, `fail`, `uncertain`; `fail`/`uncertain` need `file:line` evidence; unasked refused).
- Lead rules on `uncertain` (coverage gap included) via `--rule ID=pass|fail:REASON`.
- Findings (F1, F2, ...) block unless dismissed via `--dismiss Fn:REASON` (`<state>/findings/`).
- `APPROVED` when asked ids pass after rulings and no finding stays undismissed, else `REWORK`; close lists rulings/dismissals from `flow.py report`.

## 3. One review, one fix round
- Review 1 asks every `review` criterion; on `REWORK`, `fix` runs one round in start's slot/mode with failed criteria and blocking findings.
- Review 2 asks failed criteria and blocking findings on the diff from review 1; `APPROVED` -> READY, else STOPPED.
- Both briefs list test changes from the change's original base to the reviewed commit. Removed tests include deleted files (a rename is a deletion and an addition) and removed Python `def test` or `async def test` lines whose name is absent from the added lines of the same file. New skip markers include added lines containing `skip`, `xfail` or `expectedfailure` in any case. The lists cover paths in `test` or `tests` directories and filenames starting with `test` or ending in `_test.<ext>`, `.test.<ext>` or `.spec.<ext>`. Each list shows up to 50 entries and is for the reviewer's consideration.
- One reviewer per review in a fresh read-only session; never reuse reviewers.

## 4. Independence
- Full (`t3-code`, `paseo`): known reviewer family differing from every writer family recorded up to promotion, including rounds recorded after the approving `REVIEW` (Lead too after `--self`); `flow.py review` refuses others and `cp.py`/`slots.py promote` require `family_independent=true`.
- A `read_only` writer-role `DISPATCH` counts as a writing round only when a paired `RECEIPT` names a full 40-hex `worker_sha` (both `writer_families` and writer pairs; see `SECURITY.md`).
- Degraded (`claude-code`, `codex-cli`, `antigravity`): `family_independent=false`; fresh read-only subagent, never Lead or writer.

## 5. Wave commits
Merge commits matching `git merge-tree --write-tree` need no review. On `flow.py land` conflict, `flow.py stop` and re-plan ([escalation.md](escalation.md)).

## 6. Contracts and records
- **Mode B (default)**: Lead writes `change`, `goal` (fixing decisions), `scope`, `invariants` (noting where the base already breaks one) and `criteria`, including a `review` criterion that criteria and tests cover the goal and invariants. Before first `submit`, the writer may add criteria/tests (keeping start's fields/criteria unchanged) and returns the contract; Lead runs `flow.py plan` before `submit` (`BUILDING`, without owner decision), fixed at first `submit`.
- **Mode A (exception)**: Lead writes every criterion only when parallel changes must fit one interface, format or state, stating each item's command boundary (e.g., commands the new state refuses).
- **Records**: `flow.py rule "mode=A: <reason>" --change <C>`; `flow.py rule "repairs <change>: <item clause>" --change <C>`. Lead/writer decision lines are choices without the owner: name them as risks at close, never as owner time.
