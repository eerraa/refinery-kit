# Planning and starting a change

## 1. Contract keys

`scripts/flow.py [--repo R] [--primary P] VERB ...` drives changes from a fixed contract to the target branch.

Use UTF-8 JSON, at most 64 KB. Supply `change` (the ledger `ticket`), `goal` (non-empty text), `scope` (non-empty list of non-empty globs), `criteria` (non-empty list of `{"id", "by", "text"}` with unique ids, non-empty text, and `by` equal to `check` or `review`, with at least one `review`), and `tests` (a list of non-empty one-line texts, which may be an empty list). Optional keys are `invariants` (non-empty one-line texts, list may be empty), `requirements` (non-empty list of objects with exactly `id` and non-empty one-line `text`), and `sources` (non-empty list of paths, each non-empty, one line and UTF-8-encodable). Any other top-level key is refused.

Change, criterion and requirement ids start with an ASCII letter or digit and contain at most 64 ASCII letters, digits, dots, underscores or hyphens. Requirement ids are unique and distinct from criterion ids, using case-sensitive equality. `F` plus digits, in either case, is reserved for findings.

When `requirements` is present, cite each requirement id in criterion text and include a literal `tests` text in each `check` criterion. For citations, place the literal id after a boundary other than a letter, digit, underscore, dot or hyphen. After the id, avoid letters, digits, underscores, hyphens and a dot followed by a letter or digit. These boundary rules apply to ASCII letters and digits. A sentence-final period is allowed. Planning and loading both refuse omissions and name the offending ids.

## 2. Goal, requirements and sources

The goal states the change's decisions. State the behaviour that changes, the base behaviour that must survive, and supported inputs and hosts. For each allowed difference, explain its consequences. Say whether lists give examples or cover every case. Copy each numbered task requirement verbatim into `requirements` if it fits on one line. For longer originals, use a one-line rendering in the contract and name the original files in `sources`. Every plan checks that the paths are existing files. Other verbs accept paths whose files have disappeared. Relative paths are taken against the primary checkout. Absolute paths and paths outside the checkout are allowed. A literal `~` is never expanded. The contract keeps the paths as given. Writer and review briefs give their absolute paths, and the contract in force decides. Map the task's numbering to valid ids where needed.

For example, map task item 2, "An empty CSV keeps its header.", to requirement `Q2`. A check criterion can say "Verify Q2 with test_empty_csv_keeps_header.", with `test_empty_csv_keeps_header` in `tests`. An invariant can say "On Windows and Linux, nonempty UTF-8 CSV files keep their existing headers and row order."

## 3. Planning modes

- **Mode B (default)**. Lead writes the contract, noting where the base already breaks an invariant. Add a `review` criterion that criteria and tests cover the goal and invariants.
- **Mode A (exception)**. Lead writes every criterion only when parallel changes must fit one interface, format or state. State each item's command boundary (e.g., commands the new state refuses).

Promote changes to shared interfaces, schemas and build or test configuration one after another before the changes that depend on them.

## 4. Writer completion

The writer checks each goal decision, requirement and invariant against the criteria and tests, filling gaps with `check` or `review` criteria and tests. Writer completion in `BUILDING` keeps the latest plan's `change`, `goal`, `scope`, `invariants`, `requirements`, `sources` and each `start` criterion (`id`/`by`/`text`). To add criteria or change `tests`, return JSON `{change,criteria,tests}` (added criteria, full tests) as one object after the four answer lines:

```json
{"change": "<id>", "criteria": [every added criterion], "tests": [the full tests list]}
```

The Lead runs `flow.py plan` for this completion without owner decision in `BUILDING`. A plan file with exactly `change`, `criteria` and `tests` must name a change with a plan and a start contract. Both lists may be empty at input. The kit keeps the latest plan's fixed fields and the criteria whose ids occur at start, in latest-plan order. It appends the supplied criteria and uses the supplied tests. The resulting contract gets the usual checks, including the 64 KB limit, and its bytes determine the digest for storage and consent.

## 5. Changes and records

After `start`, changes need the owner's approval except for writer completion in `BUILDING`. Keep list order and preserve whether `requirements` is present. The script treats omitted `invariants` as an empty list. When consent is missing, the refusal prints the full command.

Record rulings with `flow.py rule TEXT [--change CHANGE]` (non-empty, one line, at most 300 characters). A named change must be live or READY. Use `flow.py rule "mode=A: <reason>" --change <C>` and `flow.py rule "repairs <change>: <item clause>" --change <C>` for those records.

## 6. Start and self builds

For changes that must land together, plan every contract first and have one read-only agent check the set before the first `start` ([delegation without a change](escalation.md#4-restart)). Ask whether each contract can be built as written and whether the contracts, sources and recorded owner decisions conflict. Take a conflict to the owner then.

Before preparing or reusing a slot or dispatching, read the [slot checks and handle-recording command](escalation.md#4-restart).

`start` accepts `--task-id T` (default `<change>-w1`). Submit runs the `slots.py receipt` checks, checks changed paths against contract scope since the start base, and requires each `tests` text in a file of the submitted commit.

With `--self`, the Lead writes and the latest `RUN_START` model counts as a writer. There is no writer brief. Read the printed contract and absolute source paths in full. Read the primary checkout's `.refinery/worker-envelope.md` if present and the applicable `AGENTS.md`, `CLAUDE.md` and `GEMINI.md` rule files in the slot for the scope. A nearer file applies to its directory.

Before building, read the whole contract against the base commit. Report ambiguous, already broken or conflicting decisions, requirements, invariants and criteria. Stop before building if the issue blocks work. For an invariant that keeps base behaviour, run the start's base commit and the change on the same inputs and compare. For the first round, check coverage and plan any writer completion before submitting. Commit on the named branch on top of the base, change only paths matching scope, include each `tests` text in a committed file and leave the slot clean. Report every failing check, unmet criterion and mismatch, including those judged acceptable.

Without a light `policy`, a self start or fix binds the run to that change. Other changes' writer rounds are refused, as is a self round after another change's writer round in the same run. Record `RUN_START` in a fresh session for another change.
