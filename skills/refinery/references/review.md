# Review (`refinery`)

Give the reviewer the brief, `.refinery/review-checklist.md` (blocks only via a criterion or invariant) and the writer's `concerns`.

## 1. Blocking standard
A finding blocks only on default git/tool config with Lead input and trusted config/hooks behaving, when reviewed commits bring in a wrong outcome that the base commit does not already give, breaking a criterion or invariant (`location`, `trigger`, `consequence`). A defect the base already has is a note or new Lead-planned change; unusual local config, misbehaving trusted parts, extra tests, wording and style are notes and never block.

## 2. Answers, findings and rulings
- Answer each asked id once (`pass`, `fail`, `uncertain`; `fail`/`uncertain` need `file:line` evidence; unasked ids refused).
- Lead rules on each `uncertain` (coverage gap included) via `--rule ID=pass|fail:REASON`.
- Findings (F1, F2, ... across reviews) block unless dismissed via `--dismiss Fn:REASON` (in `<state>/findings/`).
- `APPROVED` when asked ids pass after rulings and no finding stays undismissed, else `REWORK`; close lists rulings and dismissals from `flow.py report`.

## 3. One review, one fix round
- Review 1 asks every `review` criterion; on `REWORK`, `fix` runs one round in start's slot/mode with failed criteria (evidence, rulings) and blocking findings.
- Review 2 asks failed criteria and blocking findings on the diff from review 1; `APPROVED` -> READY, else STOPPED.
- One reviewer per review in a fresh read-only session; never reuse prior reviewers.

## 4. Independence
- Full (`t3-code`, `paseo`): known reviewer family differing from every writer family across all rounds recorded up to promotion (Lead too after `--self`, including any writer round recorded for the ticket after the approving `REVIEW`); `flow.py review` refuses others and `cp.py`/`slots.py promote` require `family_independent=true`.
- Writing rounds: every non-`read_only` writer-role `DISPATCH` (and its paired `RECEIPT`s) counts as a writing round; a `read_only` writer-role `DISPATCH` is excluded unless a paired same-ticket `RECEIPT` names a full 40-hex `worker_sha`, in which case both `writer_families` and candidate-specific writer pairs count it as a writing round.
- Degraded (`claude-code`, `codex-cli`, `antigravity`): `family_independent=false`; fresh read-only subagent, never Lead or writer.

## 5. Wave commits
Merge commits matching `git merge-tree --write-tree` need no review. On `flow.py land` conflict, `flow.py stop` and re-plan on target's new head ([escalation.md](escalation.md)).

## 6. Contracts and records
- **Mode B (default)**: Lead writes `change`, `goal` (fixing decisions), `scope`, `invariants` (stating exceptions where the base already breaks one) and required `criteria`, including a `review` criterion that criteria and tests cover the goal and invariants. Before first `submit`, the writer may add criteria and tests (keeping `change`, `goal`, `scope`, `invariants` and start's criteria unchanged) and returns the contract with its answer; Lead runs `flow.py plan` before `submit` (accepted in `BUILDING` without owner decision), fixed at first `submit`.
- **Mode A (exception)**: Lead writes every criterion only when parallel changes must fit one interface, format or state, stating each item's command boundary (e.g., commands the new state refuses).
- **Records**: `flow.py rule "mode=A: <reason>" --change <C>`; repairs: `flow.py rule "repairs <change>: <item clause>" --change <C>`. Lead/writer decision lines are choices without the owner: name them as risks at close, never as owner time.
