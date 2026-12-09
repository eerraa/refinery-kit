# Escalation (`refinery`)

## 1. What stops a change

- A second review that does not approve stops the change unless it [leaves fewer ids open](review.md#3-one-review-one-fix-round) than the first. On any host, run `flow.py stop C --reason TEXT` for writer `BLOCKED`, wrong contracts, land conflicts or no eligible reviewer. The command records BLOCKED and releases the change's IN_PROGRESS slot leases.
- Cross-family runs need a known-family roster reviewer (`families`) independent of every writer family. Follow [allocation](#3-allocation-and-limits) for both modes. Await temporarily unavailable eligible reviewers or follow [outage.md](outage.md).
- Never dispatch another model under a recorded `start`, `fix` or `review`. When its model cannot run, [outage.md](outage.md) gives the round to another model under a new record.
- Retry failed `submit` or `land` once after recording the cause and remedy (`flow.py rule`). If a retry is unjustified or fails, stop the change and ask the owner before continuing.
- [Re-plan after any stop](../SKILL.md#4-the-loop) only if a recorded change addresses the stop reason. Use the target's new head after land conflicts. `plan` refuses the stopped id without creating a successor. If the successor stops or no re-plan is justified, ask the owner before continuing. Count attempts across IDs and Lead sessions. The [review limit](review.md#3-one-review-one-fix-round) still applies.

## 2. What goes to the owner

Use `cp.py "<state>" event USER_DECISION decision=APPROVE action=<action> <field> what="<the owner's words>"`.

- `promote-protected candidate_sha=<sha>` for protected promotions.
- `governance-change candidate_sha=<sha>` for `.refinery/` changes. Land with `--allow-governance-change`.
- Contract changes needing approval (`plan` prints the command), product choices and extra scope.

## 3. Allocation and limits

- **Mode**: [`RUN_START`](../SKILL.md#3-start-of-a-run) fixes the mode for the run. A Full host uses one-family mode if the schema 2 roster has a usable `families` table with exactly one label, even with an empty member list. An absent roster, unusable table, zero labels or multiple labels means cross-family. On a Full host, the exact recorded `one-family` or `cross-family` value governs. An absent or other value means cross-family. Degraded hosts always run one-family.
- **Roster**: Use checked reviewers in both modes.
- **Cross-family allocation**: Stop if the host has only one configured family and report the lack of a cross-family reviewer. Keep at least two reviewer families, exclude unmapped models and follow roster priority. Take the first available known-family `workers` entry leaving an eligible reviewer. A `--self` start needs a known recorded Lead family.
- **Cross-family review**: In `SUBMITTED`, take the first available [eligible reviewer](#1-what-stops-a-change) from `reviewers`. Check every writer family. When the first reviewer cannot run, route changes whose writer families all differ from the next reviewer's there. Other changes wait in `SUBMITTED`.
- **One-family review**: In `SUBMITTED`, use the first roster reviewer for this host whose model differs from every writer model of the change. Compare trimmed, case-sensitive strings across rounds, including `--self` builds. Await that reviewer if temporarily unavailable. If no listed reviewer qualifies, a writer's model may review in a fresh context. The same rule governs later reviews.
- **Recorded review**: In `REVIEWING`, recover, await or retry the recorded review and model (§4), or [replace it](outage.md#3-another-reviewer).
- **Writer unavailable**: Follow §4, then [hand the round over](outage.md#2-another-writer). After a stop, draft from the stopped contract without partial code and [re-plan](#1-what-stops-a-change) for the next writer in roster order.
- **Fix**: Keep start's slot and mode. Before recording `fix`, optionally use the next available same-family writer in roster order. In a cross-family run another family requires a reviewer independent of both writer families. Wait if neither is available (e.g., the other of two families reviews). Keep the recorded `fix` model. A `--self` writer never switches.
- **Handover**: The Lead hands over to a new session (`RUN_START`) when unable to continue. Resume via §4 after usage limits or provider errors. Retry once available.

## 4. Restart

After each `delegate_task` or host equivalent, record its handle with `cp.py "<state>" event DECISION what=handle ticket=<change> task_id=<task> handle=<host id>`. On new sessions, host restarts or usage limits, resume with `flow.py next --direction`. Check status once per awaited handle (`task_status` on T3 Code). Skip `waits=-`.

For delegations without a change, record task name, model and result file path before dispatch and handle afterward via `flow.py rule TEXT` without `--change`, use the roster's `research` entry if present or ask the owner, and on restart collect the result first and redispatch only after confirmed end.

- Check the writer lease's slot on resume and before redispatch, including `--self`. Submit a finished commit under its record instead. Recover and record finished verdicts.
- Missing, `-` or unknown handle: record findings with `flow.py rule`, retain leases and await confirmed end or cancellation.
- Retry only after confirmed end without answer. Record the same handle row with `handle=-`, then dispatch under the same record and model and record the replacement handle.

Before preparing a slot, run `next`, submit finished writer commits, check leases with `cp.py "<state>" show` and run `check.py --strict`. A successful submit records a READY receipt and releases the lease. Use `check.py --reconcile` for crash leftovers and `slots.py release SLOT --reason TEXT` for unowned leases. `start` keeps a slot HEAD or slot branch tip matching a stopped change's latest submitted commit or recorded stop head on a `stopped/...` branch the owner may delete.

The previous plan governs until the ledger records the new plan. Then restore interruptions with `check.py --reconcile`. Writer completion planned during `submit` justifies retrying the refused submission.

Without a change id, `next` lists contracts and recorded plans. `next --direction` shows the charter path, its first 12 lines and global rulings since the latest charter decision (all without one). If `charter.md` is missing or mismatches the record, it flags the mismatch and shows the saved revision's path and first 12 lines if available. Resume from the first writer slot, submitted commit, stop reason, rulings and verdict files (including unrecorded verdicts). `RUN_START` preserves earlier reviews.

`report` marks rulings and dismissals when the Lead shares a writer family. Its whole-ledger model runs exclude `--self` builds. Each change's last one-family verdict lists the writer models through that verdict and the dispatched reviewer model. Totals identify a one-family latest run even before review.

## 5. Land and promotion refusals

One approved commit descending from the target head is the candidate. Otherwise land merges in the order given. A conflict refusal reports the change and paths and lands nothing. Stop the conflicting change and follow [the re-plan guidance](#1-what-stops-a-change).

Gate or promotion refusals leave changes READY. Follow [the retry limits](#1-what-stops-a-change). Promotion checks the target allowlist and exact candidate in any required [owner decision](#2-what-goes-to-the-owner). If all changes are on the target with matching `PROMOTE` rows, retrying land records the land decision without another gate or promotion.

## 6. Gate trouble

Gate, promotion and reconciliation wait up to 10800 seconds for the gate lock. Land and stop wait up to 10800 seconds for the land lock, which land holds during its gate. `checks.gate_timeout_seconds` (default 900) applies separately to the gate command and each `post_prepare` invocation in gates, slot preparation (including start and fix) and slot creation by `slots.py init`.

The isolated gate stores receipts in `<state>/gates/`. Land reuses a passing receipt matching the final candidate tree, current trusted config and gate command. Without a matching receipt, land runs `slots.py gate` once on that tree, including after fast-only submit or changes to config, command or tree. A failed rerun invalidates that key's previous pass.

Receipt `test_count` is an integer or `null` (unknown or provisional). Reuse requires a positive integer count, including from the former built-in summary. A count error or `unittest_zero_tests: true` prevents reuse. Adding a pattern changes the config digest. An absent, null or blank count regex fails with `test count unknown: set checks.gate_count_regex`. Zero fails with `no tests ran`, even when exit code and success regex pass.

Combined gate command output replaces `<state>/logs/gate-<receipt key>.log`. The receipt keeps the last 20 lines. Pre-launch failures leave older logs in place. Ignore older logs for the current failure. On failure with a new log, `slots.py gate` and `flow.py land` print `log: <path>` on stderr before the failure. `flow.py submit` prints `gate: <receipt>` on stdout after isolated gate failure, preceded by `log: <path>` if it wrote a new log.

A log-write `OSError` fails the gate and appears among the failure reasons. No `log:` line appears and any earlier log for that key stays. The receipt's `setup_error` records the log-write error, or the subsequent setup error if both occur.

A failed submit check exits 1 with `FAIL` lines and, for gate or fast-check failures, the reason and available output tail. With `checks.gate_at_submit` `false`, submit runs the trusted `checks.fast_cmd` in the slot with the gate environment, timeout and heavy lock, logging to `<state>/logs/`. The fast check must preserve tracked files and HEAD. If it changes tracked files or moves HEAD, resolve the failure before retrying submit.
