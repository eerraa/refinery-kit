# Review (`refinery`)

Give reviewers the brief and writer `concerns`.

## 1. Blocking standard
Follow the review brief's blocking standard.

## 2. Answers, findings and rulings
- Judge each asked id independently. Answer once. Unasked ids are refused.
- Fail needs a demonstrated violation of that id, including a broken carried criterion or open carried finding. Name the clause kind and id, trigger, expected and observed outcomes, and base outcome for regressions. Give file:line if available.
- For uncertain, stated cases must hold. Name the undecided coverage gap. Otherwise pass.
- Use `--rule ID=pass|fail:REASON` only on uncertain answers. `flow.py report` lists rulings and dismissals.

## 3. One review, one fix round
- Review 1 asks all review criteria. REWORK allows one fix in start's slot/mode. Review 2 reads the fix diff and revisits failures and blocking findings. Approval gives READY, otherwise STOPPED.
- Second-review findings may block anywhere in the change. Preview `verdict` marks with `--dry-run`. For a marked dismissal, give `--dismiss Fn:REASON` and record the follow-up link described in [flow.md](flow.md). Otherwise it blocks.
- Pass a carried F id only when closed. Lead rulings never defer open carried defects.
- Both briefs list [test changes](flow.md#test-changes-in-review-briefs). Use a fresh read-only reviewer each time.

## 4. Independence
- Full (`t3-code`, `paseo`): `flow.py review` requires a known roster family (`families`) differing from every writer family. `cp.py` and `slots.py promote` require `family_independent=true`, counting recorded writer families through promotion, including rounds after the approving `REVIEW` and the Lead after `--self`.
- A `read_only` writer-role `DISPATCH` counts in both `writer_families` and writer pairs only with a paired `RECEIPT` naming a full 40-hex `worker_sha` (see `SECURITY.md` at the repository root).
- Degraded (`claude-code`, `codex-cli`, `antigravity`): `family_independent=false`. Use a fresh read-only subagent, never the Lead or a writer of the change.

## 5. Wave commits
Merge commits matching `git merge-tree --write-tree` need no review. See [land conflicts](escalation.md#1-what-stops-a-change).

## 6. Contracts and records
- **Mode B (default)**. Lead writes the [contract](flow.md#contract), noting where the base already breaks an invariant. Add a `review` criterion that criteria and tests cover the goal and invariants.
- **Writer completion** in `BUILDING` keeps the latest plan's `change`, `goal`, `scope`, `invariants`, `requirements`, `sources` and each `start` criterion (`id`/`by`/`text`). To add criteria or change `tests`, return JSON `{change,criteria,tests}` (added criteria, full tests). Lead runs `flow.py plan` before first `submit` without owner decision.
- **Mode A (exception)**. Lead writes every criterion only when parallel changes must fit one interface, format or state. State each item's command boundary (e.g., commands the new state refuses).
- **Records**. `flow.py rule "mode=A: <reason>" --change <C>` and `flow.py rule "repairs <change>: <item clause>" --change <C>`. At close report Lead/writer decision lines (choices without the owner) as risks, never as owner time.
