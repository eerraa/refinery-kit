# Security Policy & Threat Model

## Supported Versions

Only the latest release on `main` is actively maintained.

## Trust Boundaries

`refinery-kit` enforces deterministic workflow invariants for single-user developer workstations running multi-agent coding sessions:

1. **Trusted Governance vs. Untrusted Candidate Code**:
   - In **`team` mode**, `.refinery/config.json` and `.refinery/hooks/*` are loaded strictly from the committed integration branch (or `HEAD`), never from unreviewed working-tree edits inside worker slots.
   - In **`private` mode**, the kit uses `.refinery/config.json` and `.refinery/hooks/*` in the primary checkout as they are. Changing the config or a hook changes the gate receipt key, so promotion requires a new gate run; processes running as the same OS user can change them (see section 4).
   - Configured hooks and gate scripts are snapshotted into `.refinery/state/trusted-hooks/` by raw bytes with SHA-256 verification before execution.
2. **Isolated Gate Execution**:
   - `slots.py gate` executes candidate verification (serialized via `.gate.lock`) inside a fresh detached worktree (`<worktrees_dir>/.g-<8hex>`) with a sanitized environment (stripping common secret/token variables) and full process-tree termination (Win32 `CREATE_SUSPENDED` Job Object on Windows; process-group `SIGKILL` on POSIX). Receipts under `.refinery/state/gates/` are keyed by the candidate's tree SHA, the trusted config digest, and the gate command digest (not candidate, base, or ticket commits); a provisional failing receipt is written before execution so a failing rerun replaces any earlier passing receipt for the same tree, config, and command.
   - Temp gate cleanup verifies that the temporary checkout is directly under the gate root and has the same directory identity (`st_dev`, `st_ino`), removes it in a single walk that unlinks symlinks, NTFS junctions, and other reparse points without descending into them, and runs `git worktree prune` (avoiding `git worktree remove` junction recursion on Git `< 2.54`).
   - Under `.gate.lock`, new gates and `check.py --reconcile` use the same no-follow cleanup on leftover `.g-<8hex>` entries and prune their registrations. Before cleanup, reconcile saves any torn ledger tail to `MERGE_LEDGER.torn` and restores missing or mismatched contracts from revisions whose bytes match the ledger digest. It handles any pending promotion after cleanup.
   - On Windows, Refinery sets `NoDefaultCurrentDirectoryInExePath=1`, resolves bare executables strictly from explicit `PATH` entries (use `.\` for sibling batch calls in hooks), and refuses `%`/`!`/`"` arguments to `.cmd`/`.bat` shims to prevent `cmd.exe` expansion or splitting.
   - By default (`checks.gate_at_submit` absent or `true`), `flow.py submit` runs that same isolated gate runner on the submitted commit (storing its tree-keyed receipt under `.refinery/state/gates/` and holding `.gate.lock`). `flow.py land` reuses a passing receipt when promoting the same tree under the same trusted config and gate command, and otherwise runs the gate on the candidate tree. Only when the trusted config sets `checks.gate_at_submit` to `false` does `flow.py submit` run `checks.fast_cmd` inside the writer's slot (sanitized environment, timeout, and process-tree termination, without the fresh worktree). A `fast_cmd` run never writes a gate receipt. `flow.py land` still requires a passing gate receipt before promotion.
3. **Promotion & Consent Chain**:
   - Promotions via `slots.py promote` require a passing Lead-owned gate receipt for the exact candidate tree under the trusted config and gate command current at promotion, plus exact 40-hex commit SHAs, matching same-ticket writer `DISPATCH` + `RECEIPT`, pre-review ledger provenance, verified wave `--no-ff` membership (`git merge-tree --write-tree`), exact-case promotion target allowlisting, and compare-and-swap `git update-ref`.
   - `RUN_START` fixes the review mode. Full hosts use a one-family run when the user's schema 2 roster has a usable `families` table with exactly one label, and a cross-family run otherwise. Degraded hosts always run one-family. Both modes require a checked, fresh read-only reviewer separate from the Lead and every writer, with a separate task id and one verdict per task. One-family runs record `family_independent=false`. In one-family runs, use a roster reviewer whose model differs from every writer model when one is listed.
   - When the approving review's run or the latest run is cross-family, promotion requires independence. Every matched row in the review chain must come from a cross-family run. The reviewer's family must be known and differ from every writer family of the change across every ledger row recorded up to promotion, including writer rounds recorded after the approving `REVIEW`. A `read_only` writer-role `DISPATCH` is excluded unless a paired same-ticket `RECEIPT` names a full 40-hex `worker_sha`, in which case both `writer_families` and candidate-specific writer pairs count it as a writing round.
   - Protected branches and `.refinery/**` diffs each require an explicit, operation-specific `USER_DECISION` (`decision=APPROVE action=<action>`) with latest-wins revocation.
   - `flow.py land` merges approved commits only by script (each merge commit holds the `git merge-tree --write-tree` tree of its two parents and is built without a working tree, refusing any conflict, with nothing edited by hand) and reaches the target only through `slots.py gate` and `slots.py promote`, which refuses any extra commit that does not pass the `git merge-tree --write-tree` check above.
4. **Known OS-Level Boundary**:
   - On a single-user workstation, `refinery-kit` does not provide kernel-level sandboxing and does not detect changes that candidate test processes or other processes running as the same OS user make to the repository or to `.refinery/state/`. For untrusted code, run gates inside an isolated container or VM.

## Known limits

- `slots.py prepare` (which `flow.py start` and `fix` run) checks a slot out with git's defaults, so an ignored file in the slot can be replaced by a tracked file of the base.
- When `checks.gate_at_submit` is `false`, `flow.py submit` checks the slot before and after `checks.fast_cmd`; untracked files that appear in between are not part of the commit and are ignored.
- A gate receipt is a file under `.refinery/state/gates/` that candidate test processes or other processes running as the same OS user can write or modify; the kit does not detect such changes.
- The gate requires a positive test count from `checks.gate_count_regex`, and receipt reuse requires a positive integer count. The pattern detects a run with no counted tests or no matching count line. Candidate code controls the output and can print a false count or register empty tests.
- The kit fsyncs appended ledger rows and atomic state file writes. On POSIX it also syncs directories on a best-effort basis when it replaces a state file or creates the ledger through an append or `slots.py init`. Atomic file writes also sync the parents of any directories they create. Recovery tests end processes between writes. Power loss has not been tested. On Windows, the durability of a rename depends on the file system.
- If a process dies after binding a slot lease and before recording its `DISPATCH`, `check.py --strict` identifies the slot and task. For `flow.py start` or `fix`, release the slot with `slots.py release SLOT --reason TEXT` and retry the verb. For `cp.py event DISPATCH`, retry the same event. A process that dies earlier can leave an unbound reservation that `check.py` does not report. Release it before retrying.
- After a squash merge on a host, reset the local target branch to the host's branch and rerun `slots.py init`; `slots.py prepare` resets a slot whose commit the ledger records as promoted and refuses, as before, a commit that is neither recorded as promoted nor held by another branch (until `slots.py prepare SLOT --base <target> --force-reset-unpromoted` resets it).
- `flow.py land` refuses merges that conflict; stop the conflicting change with `flow.py stop` and plan its work again as a new change based on the target's new head ([escalation.md](skills/refinery/references/escalation.md#1-what-stops-a-change)).
- Atomic state and log writes use a sibling `.tmp` file. If writing or replacing a gate log fails, the temporary file can remain in `.refinery/state/logs/`. See [Gate trouble](skills/refinery/references/escalation.md#6-gate-trouble) for interpreting the log and receipt.

## Reporting a Vulnerability

Please report security issues privately via GitHub Security Advisories on the repository rather than opening a public issue.
