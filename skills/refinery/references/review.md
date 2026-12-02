# Review (`refinery`)

How `flow.py review` and `verdict` judge a change. Give reviewers the repository's `.refinery/review-checklist.md` with the brief; its items block only through a criterion or an invariant of the contract.

## 1. Blocking standard
A finding blocks only when, on the default configuration of git and the tools, with the Lead's input and the repository's trusted config and hooks behaving, content of the reviewed commits gives a wrong outcome that breaks a criterion of the contract or one of its invariants. Unusual local configuration, misbehaving trusted parts, more tests, wording and style are notes; notes never change the verdict.

## 2. Answers and findings
- The reviewer answers each asked criterion id exactly once with `pass`, `fail` or `uncertain`; `fail` and `uncertain` need evidence (file:line and why). Ids that were not asked are refused.
- The Lead rules on each `uncertain` with `--rule ID=pass:REASON` or `--rule ID=fail:REASON`.
- A finding names its location, trigger and consequence. Findings are numbered F1, F2, ... in file order, continuing across the change's reviews.
- Each finding blocks unless the Lead dismisses it with `--dismiss Fn:REASON`; the reason is recorded with the finding in `<state>/findings/`.
- The verdict is `APPROVED` when every asked id passes after the rulings and no finding stays undismissed, else `REWORK`.

## 3. One review, one fix round
- The first review asks every `review` criterion of the contract.
- After `REWORK`, `fix` gives the writer one round in the same slot; its brief lists the failed criteria with evidence and rulings, and the blocking findings.
- The second review asks only the failed criteria and the blocking findings, by id, and reads the difference between the commit the first review read and the fixed commit.
- An approving second review makes the change READY; any other verdict stops it.
- Every review is a fresh read-only dispatch; never reuse or message an earlier reviewer.

## 4. Independence
- Full hosts (`t3-code`, `paseo`): the reviewer's family must be known and differ from every writer family of the change, in every round (the Lead's too after `--self`). `flow.py review` refuses any other reviewer, and `cp.py` and `slots.py promote` refuse an approval without `family_independent=true`.
- Degraded hosts (`claude-code`, `codex-cli`, `antigravity`): reviews record `family_independent=false`; the reviewer is a fresh read-only subagent, never the Lead or the writer.

## 5. Wave commits
A merge commit whose tree equals `git merge-tree --write-tree` of its two parents needs no review. `slots.py promote` refuses any other extra commit; when `flow.py land` refuses a conflict, stop the conflicting change with `flow.py stop` and plan its work again as a new change based on the target's new head ([escalation.md](escalation.md)).
