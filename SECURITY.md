# Security Policy & Threat Model

## Supported Versions

Only the latest release on `main` is actively maintained.

## Trust Boundaries

`refinery-kit` enforces deterministic workflow invariants for single-user developer workstations running multi-agent coding sessions:

1. **Trusted Governance vs. Untrusted Candidate Code**:
   - In **`team` mode**, `.refinery/config.json` and `.refinery/hooks/*` are loaded strictly from the committed integration branch (or `HEAD`), never from unreviewed working-tree edits inside worker slots.
   - In **`private` mode**, primary-checkout governance and hooks are SHA-256-pinned in `.refinery/state/host.json`. Any drift requires an explicit, latest-wins, operation-scoped `USER_DECISION` (`decision=APPROVE action=anchor-drift`) before `slots.py init` re-anchors.
   - Configured hooks and gate scripts are snapshotted into `.refinery/state/trusted-hooks/` by raw bytes with SHA-256 verification before execution.
2. **Isolated Gate Execution**:
   - `slots.py gate` executes candidate verification inside a fresh detached worktree (`<worktrees_dir>/.g-<8hex>`) with a sanitized environment (stripping common secret/token variables) and full process-tree termination (Win32 `CREATE_SUSPENDED` Job Object on Windows; process-group `SIGKILL` on POSIX). Receipts under `.refinery/state/gates/` are keyed by the candidate's tree SHA, the trusted config digest, and the gate command digest (not candidate, base, or ticket commits); a provisional failing receipt is written before execution so a failing rerun replaces any earlier passing receipt for the same tree, config, and command.
   - Before and after gate execution (serialized via `.gate.lock`), `slots.py` checks promotion target refs, `refs/replace`, `.git/config`, `.git/hooks`, `host.json`, `.promote.journal.json`, `QUEUE.json` core identity, `trusted-hooks/`, `gates/`, and `MERGE_LEDGER.jsonl` prefix/sensitive-event integrity.
   - On Windows, temp gate cleanup unlinks NTFS junctions and symlinks non-recursively, verifies directory identity (`st_dev`, `st_ino`), removes verified plain files bottom-up, and runs `git worktree prune` (avoiding `git worktree remove` junction recursion on Git `< 2.54`).
   - On Windows, Refinery sets `NoDefaultCurrentDirectoryInExePath=1`, resolves bare executables strictly from explicit `PATH` entries (use `.\` for sibling batch calls in hooks), and refuses `%`/`!`/`"` arguments to `.cmd`/`.bat` shims to prevent `cmd.exe` expansion or splitting.
   - By default (`checks.gate_at_submit` absent or `true`), `flow.py submit` runs that same isolated gate runner on the submitted commit (storing its tree-keyed receipt under `.refinery/state/gates/` and holding `.gate.lock`) and does not run `checks.fast_cmd`; `flow.py land` reuses the receipt when promoting the same tree under the same trusted config and gate command, and gates any new merged tree once. Only when the trusted config sets `checks.gate_at_submit` to `false` does `flow.py submit` run `checks.fast_cmd` inside the writer's slot (sanitized environment, timeout, and process-tree termination, without the fresh worktree or tamper checks); a `fast_cmd` run never writes a gate receipt or replaces `slots.py gate`, and `flow.py land` runs the gate before promotion.
3. **Promotion & Consent Chain**:
   - Promotions via `slots.py promote` require a passing Lead-owned gate receipt for the exact candidate tree under the trusted config and gate command current at promotion, plus exact 40-hex commit SHAs, matching same-ticket writer `DISPATCH` + `RECEIPT`, pre-review ledger provenance, Full-host cross-family independence (the reviewer's family must be known and differ from every writer family of the change, in every round), verified wave `--no-ff` membership (`git merge-tree --write-tree`), exact-case promotion target allowlisting, and compare-and-swap `git update-ref`.
   - Protected branches, `.refinery/**` diffs, anchor drift, and anchor recovery each require an explicit, operation-specific `USER_DECISION` (`decision=APPROVE action=<action>`) with latest-wins revocation.
   - `flow.py land` merges approved commits only by script (each merge commit holds the `git merge-tree --write-tree` tree of its two parents and is built without a working tree, refusing any conflict, with nothing edited by hand) and reaches the target only through `slots.py gate` and `slots.py promote`, which refuses any extra commit that does not pass the `git merge-tree --write-tree` check above.
4. **Known OS-Level Boundary**:
   - On a single-user workstation where candidate test processes run under the same OS user account as the Lead, `refinery-kit` provides **tamper detection** (fail-closed refusal on state/hook/ref mutation), not kernel-level sandboxing. For untrusted third-party code, run gates inside an isolated container or VM.

## Known limits

- `slots.py prepare` (which `flow.py start` and `fix` run) checks a slot out with git's defaults, so an ignored file in the slot can be replaced by a tracked file of the base.
- When `checks.gate_at_submit` is `false`, `flow.py submit` checks the slot before and after `checks.fast_cmd`; untracked files that appear in between are not part of the commit and are ignored.
- A gate receipt is a file that candidate code running as the same OS user can write: a gate run that sees `.refinery/state/gates/` change fails, but a receipt so written for another tree is not removed.
- If the process dies between preparing a slot and recording the dispatch (`flow.py start` or `fix`), the slot stays reserved until `flow.py stop`.
- After a squash merge on a host, reset the local target branch to the host's branch and rerun `slots.py init`; `slots.py prepare` resets a slot whose commit the ledger records as promoted and refuses, as before, a commit that is neither recorded as promoted nor held by another branch (until `slots.py prepare SLOT --base <target> --force-reset-unpromoted` resets it).
- `flow.py land` refuses merges that conflict; stop the conflicting change with `flow.py stop` and plan its work again as a new change based on the target's new head ([escalation.md](skills/refinery/references/escalation.md)).

## Reporting a Vulnerability

Please report security issues privately via GitHub Security Advisories on the repository rather than opening a public issue.
