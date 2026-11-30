# Blocker Escalation, Provider Failover & Restart Recovery

Load this reference when a ticket hits `REWORK` cap 2, a blocker stalls progress, a provider fails, or a session resumes after interruption.

## 1. Blocker Classification (Before Any Escalation)
1. **Evidence-Limited** *(unobserved failure, e.g., device-only, flaky CI, or remote runtime bug that local checks cannot reproduce)*:
   - Localize only enough to narrow the fault (e.g., one bisect against a known-good base), then stop localizing.
   - Dispatch one single-question diagnostic build recording **both sides** of the failing exchange.
   - Never promote diagnostic-only revisions; keep them on `probe/*` branches and archive captures before recycling the slot.
   - Run diagnostic review in parallel: data-invalidating flaws stop the run; other notes gate only interpreting the capture.
   - Feed the measured constraint into a fail-first local test before implementing a fix.
2. **Reasoning-Limited** *(evidence exists; root cause or design is contested)*:
   - An attempt counts ONLY when backed by concrete evidence testing a distinct root-cause hypothesis (reruns, syntax fixes, and guesses do not count).
   - Attempts 1–2: Lead scopes distinct hypotheses and executes via worker slots (no advisor).
   - After 3 failed distinct attempts: consult one cross-family advisor (Full mode) or fresh-context diagnostic subagent (Degraded mode) with symptoms, evidence, file paths, and what each attempt tested (no diagnosis anchoring).
   - After 4th distinct failure (or on user request): run a 3-peer committee (Full mode: two cross-family advisors in parallel, up to 2 rebuttal rounds as fresh dispatches; Degraded mode: escalate to user with complete evidence summary).

## 2. Drift & Budget Hygiene
- Every blocked ticket must record an `open_question`; skip steps that do not move it (no confidence re-runs or re-testing settled premises).
- Pre-existing unrelated defects get separate tickets and block only if they invalidate current measurements.
- Never cut required verification to fit a timeout or resource budget — name the binding budget and split the work cleanly.

## 3. Provider Outage / Refusal Failover
- On provider outage or refusal, re-dispatch the same role on another available model while preserving `author_family != reviewer_family` on Full hosts, log `ESCALATION`, and notify the user.
- If no cross-family reviewer is available on a Full host, **STOP and report** — never silently degrade to same-family approval.

## 4. Restart & Compaction Recovery
1. Inspect live control-plane state and worktrees first:
   - `python3 "<skill-dir>/scripts/cp.py" "<state>" show`
   - `python3 "<skill-dir>/scripts/slots.py" --repo "<repo>" status`
2. If `.promote.journal.json` exists, run `check.py --repo "<repo>" --reconcile` (stops safely if target ref drifted to an unexpected third OID).
3. On T3 Code after a `server restart` notice: call `task_status` **once** on in-flight `taskId`s and inspect `git log -1` / `git status -sb` in assigned slots to salvage committed `worker_sha`s before releasing leases or re-dispatching.
4. Salvage any already-committed `worker_sha` or `approved_sha` before preparing/resetting slots.
5. Recording `RUN_START` after a restart does not invalidate earlier reviews.
