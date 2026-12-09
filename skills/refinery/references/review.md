# Review (`refinery`)

Give reviewers the brief and writer `concerns`.

## 1. Blocking standard

Follow the review brief's blocking standard. A finding blocks only when, on the default configuration of Git and the tools, with the Lead's input and the repository's trusted config and hooks behaving, the reviewed commits bring in a wrong outcome that the base commit does not already give and that breaks a contract criterion or invariant. Each finding blocks unless the Lead dismisses it. A defect the base already has is a note, which the Lead may plan as a new change. Unusual local configuration, misbehaving trusted parts, more tests, wording and style are also notes. Notes never change the verdict.

## 2. Answers, findings and rulings

The brief names a verdict file when one can be prepared. The reviewer writes the JSON there or answers with it. The Lead passes a file holding it to `verdict --file`.

The submitted commit's verdict file is `{"review_sha", "answers": [{"id", "answer", "evidence"}], "findings": [{"location", "trigger", "consequence"}], "notes": [text]}`. The `findings` key is optional.

- Judge each asked id independently. Give one answer (`pass`, `fail` or `uncertain`) per asked id. Unasked ids are refused.
- Fail needs a demonstrated violation of that id, including a broken carried criterion or open carried finding. Name the clause kind and id, trigger, expected and observed outcomes, and base outcome for regressions. Give file:line if available.
- For uncertain, stated cases must hold. Name the undecided coverage gap. Otherwise pass.
- Give evidence for fail and uncertain answers. A fail stands. Give exactly one `--rule ID=pass|fail:REASON` per uncertain answer. Rulings on other answers are refused.
- Findings get successive ids F1, F2, ... in file order across reviews. `--dismiss Fn:REASON` names a finding in this verdict file. Ruling and dismissal reasons need a non-space character.

A verdict records APPROVED and gives READY when every asked id passes after rulings and all findings are dismissed. Otherwise it records REWORK. A first review then gives REWORK. A second review gives REWORK once more when it leaves fewer failed ids and blocking findings open than the first, and STOPPED otherwise. A third review that does not approve gives STOPPED. `verdict --dry-run` validates the verdict, queue and review provenance and shows the resulting state and same marks without writing.

## 3. Reviews and fix rounds

Before preparing or reusing a slot or dispatching, read the [slot checks and handle-recording command](escalation.md#4-restart).

`review` and `fix` accept `--task-id T`. `fix` defaults to `<change>-w<round>`. Review 1 asks all review criteria. Each REWORK allows one fix in start's slot and mode, on its branch at the submitted commit. The fix lines identify failed criteria with evidence and rulings, and blocking findings. For `fix --self`, read the printed contract, slot path, fix lines and any absolute source paths. The Lead receives no brief. Before editing, follow the [self-build checks](contract.md#6-start-and-self-builds).

A later review reads the diff from the previous reviewed commit and revisits failed criteria and blocking findings by id. Answer for the whole carried criterion in the contract in force, citing removal as evidence for pass if its id is absent. Pass a carried F id only when its defect is closed, wherever it was fixed. Lead rulings never defer open carried defects.

Later-review findings may block anywhere in the change. Preview marks with `verdict --dry-run`. A new finding gets the mark `outside fix diff: Fn <path>` when its location's path is absent from the diff between reviewed commits. `fix diff unavailable` means obtaining the diff failed. Check where the defect actually lies.

Before writing, preview and recording refuse dismissals of marked findings or any dismissal with an unavailable fix diff unless the ledger links it to a follow-up. The refusal names each finding with its mark. See the [ruling text and state constraints](contract.md#5-changes-and-records). Run `flow.py plan FILE`, then `flow.py rule "repairs <change>: Fn <what it repairs>" --change <follow-up id>` before giving `--dismiss Fn:REASON`. The ruling must start with `repairs <change>: Fn`, followed by the ruling's end or a non-digit. The follow-up must be a different change in PLANNED, BUILDING, SUBMITTED, REVIEWING, REWORK, FIXING, READY or PROMOTED. Without the link the finding blocks.

## 4. Independence

Use a checked, fresh read-only reviewer each time, never the Lead or a writer of the change. Give each review its own task id and record one verdict per task. Follow the [recorded run mode and allocation rules](escalation.md#3-allocation-and-limits).

- Cross-family run: Every review round requires a known reviewer family differing from every writer family of the change. Use the roster's `families` table. Approval requires `family_independent=true` and a cross-family `RUN_START` for every row in its review chain. Promotion requires independence when the review's run or the latest run is cross-family. Promotion counts recorded writer families through promotion, including rounds after the approving `REVIEW` and the Lead after `--self`. A review dispatched with `--fallback` ([outage.md](outage.md#4-no-other-family-can-run)) is never independent and is accepted all the same.
- A `read_only` writer-role `DISPATCH` counts in `writer_families` and writer pairs only with a paired `RECEIPT` naming a full 40-hex `worker_sha` (see root `SECURITY.md`).
- One-family run: `family_independent=false`. Use a roster reviewer whose model differs from every writer's when one is listed. Follow the [one-family reviewer rule](escalation.md#3-allocation-and-limits).

## 5. Wave commits

Merge commits matching `git merge-tree --write-tree` need no review. See [land conflicts](escalation.md#1-what-stops-a-change).

## 6. Test evidence

Review briefs show reviewed and original base tree test counts from passing receipts under the current trusted config and gate command. A tree displays as `unknown` without a matching passing receipt containing a positive integer count. Each test-change list shows up to 50 entries, and Git failures can leave it incomplete.

- **Removed test files** are deleted paths in a `test/` or `tests/` directory, with a basename starting with `test`, or with a stem ending in `_test`, `.test` or `.spec` before the extension.
- **Changed test and build definitions** are added, modified or deleted paths matching `gate_definition_globs` under contract scope's pattern rules.
- **New skip or disable markers** are added lines in test files or changed definitions matching `checks.skip_regex`. With the key absent, null or blank, the defaults match `skip`, `xfail`, `expectedfailure`, `#if 0`, the `DISABLED_` prefix and the CTest properties `DISABLED` and `WILL_FAIL`, case-insensitively. If an invalid pattern reaches the brief, the brief reports fallback to defaults.
