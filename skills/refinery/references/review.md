# Review (`refinery`)

Give the reviewer the brief, `.refinery/review-checklist.md` and writer `concerns`.

## 1. Blocking standard
The review brief states the blocking standard.

## 2. Answers, findings and rulings
- Judge each asked id independently. Answer it once. Unasked ids are refused.
- Fail requires a demonstrated violation of that id, including a broken carried criterion or open carried finding. Name the clause kind and id, trigger, expected and observed outcomes, and base outcome for regressions. Give file:line if available.
- For uncertain, stated cases must hold. Name the coverage gap the contract leaves undecided. Otherwise pass.
- Use `--rule ID=pass|fail:REASON` only on uncertain answers. `flow.py report` lists rulings and dismissals.

## 3. One review, one fix round
- Review 1 asks every review criterion. REWORK allows one fix in start's slot/mode. Review 2 reads the fix diff and revisits failures and blocking findings. Approval gives READY, else STOPPED.
- Second-review findings may block anywhere in the change. `verdict` marks new findings outside the fix diff. Preview with `--dry-run`. If a new defect lies outside the fix diff, dismiss only with `--dismiss Fn:REASON` naming a follow-up planned with `flow.py plan`. Otherwise it blocks.
- Answer a carried F id with pass only when its defect is closed. Lead rulings never defer open carried defects.
- Both briefs list [test changes](flow.md#test-changes-in-review-briefs).
- Use a fresh read-only reviewer each time.

## 4. Independence
- Full (`t3-code`, `paseo`): known reviewer family differing from every writer family recorded up to promotion, including rounds recorded after the approving `REVIEW` (Lead too after `--self`); `flow.py review` refuses others and `cp.py`/`slots.py promote` require `family_independent=true`.
- A `read_only` writer-role `DISPATCH` counts as a writing round only when a paired `RECEIPT` names a full 40-hex `worker_sha` (both `writer_families` and writer pairs; see `SECURITY.md`).
- Degraded (`claude-code`, `codex-cli`, `antigravity`): `family_independent=false`; fresh read-only subagent, never Lead or writer.

## 5. Wave commits
Merge commits matching `git merge-tree --write-tree` need no review. On `flow.py land` conflict, `flow.py stop` and re-plan ([escalation.md](escalation.md)).

## 6. Contracts and records
- **Mode B (default)**. Lead writes the [contract](flow.md#contract), noting where the base already breaks an invariant. Include a `review` criterion that criteria and tests cover the goal and invariants. Before first `submit`, the writer may add criteria and tests under those rules. Lead runs `flow.py plan` during `BUILDING` without owner decision.
- **Mode A (exception)**: Lead writes every criterion only when parallel changes must fit one interface, format or state, stating each item's command boundary (e.g., commands the new state refuses).
- **Records**: `flow.py rule "mode=A: <reason>" --change <C>`; `flow.py rule "repairs <change>: <item clause>" --change <C>`. Lead/writer decision lines are choices without the owner: name them as risks at close, never as owner time.
