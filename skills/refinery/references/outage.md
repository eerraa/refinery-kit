# When a model cannot run (`refinery`)

Read this when a writer or reviewer ends without an answer, a provider refuses or limits a model, or only one model family can run. Where escalation.md says to await the recorded model or to stop the change, the paths here come first.

## 1. First steps

- Confirm the run ended or cancel it ([restart](escalation.md#4-restart)). Two agents never share a slot.
- A provider failure is no attempt at the work. It counts toward no limit on repeated problems.
- Before sending work back to a provider that just failed, send that model a one-line task with the same options. Dispatch the work when it answers.
- To retry the same model, record `handle=-` and dispatch under the same record.

## 2. Another writer

`handover C --model M --reason TEXT` gives a BUILDING or FIXING round to another model. The slot, branch, base and round stay, and so do the commits in the slot. It prints the task, brief and slot. Dispatch the brief and record the handle. Both models count as writers of C, so a cross-family reviewer must differ from both families. A `--self` round has no handover. After `stop`, a re-planned change still starts without the stopped change's code.

## 3. Another reviewer

`review C --model M --replace` dispatches again a REVIEWING or CHECKING review that has no verdict. It counts no review round and asks the same ids. M must differ from the recorded reviewer. The earlier reviewer's verdict file and any late answer are void: pass only the new task's file to `verdict`. The [reviewer rules](review.md#4-independence) apply to M.

## 4. No other family can run

In a cross-family run, when every reviewer of a family that wrote none of C has failed or is missing from the host, add `--fallback "REASON"` to `review` (with or without `--replace`) or to `cover`. It admits a reviewer of a writer's known family in a fresh context. When the roster lists a model of that family that wrote none of C, the script requires it: if that model cannot run either, wait or ask the owner. Name in REASON the reviewers that failed. The review is recorded with `family_independent=false`. Promotion accepts it, and `land` (`fallback_review=`), `report` and `release` name the change. `--fallback` is refused for a reviewer that is independent. Use it for an outage, never to save time, and name it in the closing report.

An owner with one provider needs none of this: a roster whose `families` table has one label gives a one-family run from the start.

The [check at the start of a run](../SKILL.md#3-start-of-a-run) exists for this: a reviewer that cannot run protects nothing.
