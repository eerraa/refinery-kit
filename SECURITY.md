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
   - `slots.py gate` executes candidate verification inside a fresh detached worktree (`<worktrees_dir>/.g-<8hex>`) with a sanitized environment (stripping common secret/token variables) and full process-tree termination (Win32 `CREATE_SUSPENDED` Job Object on Windows; process-group `SIGKILL` on POSIX).
   - Before and after gate execution (serialized via `.gate.lock`), `slots.py` checks promotion target refs, `refs/replace`, `.git/config`, `.git/hooks`, `host.json`, `.promote.journal.json`, `QUEUE.json` core identity, `trusted-hooks/`, `gates/`, and `MERGE_LEDGER.jsonl` prefix/sensitive-event integrity.
   - On Windows, temp gate cleanup unlinks NTFS junctions and symlinks non-recursively, verifies directory identity (`st_dev`, `st_ino`), removes verified plain files bottom-up, and runs `git worktree prune` (avoiding `git worktree remove` junction recursion on Git `< 2.54`).
   - On Windows, Refinery sets `NoDefaultCurrentDirectoryInExePath=1`, resolves bare executables strictly from explicit `PATH` entries (use `.\` for sibling batch calls in hooks), and refuses `%`/`!`/`"` arguments to `.cmd`/`.bat` shims to prevent `cmd.exe` expansion or splitting.
   - `flow.py submit` runs the trusted `checks.fast_cmd` on a writer's commit inside that writer's slot with the gate's sanitized environment, timeout and process-tree termination but without the gate's fresh worktree or tamper checks, so it filters work before review and never replaces `slots.py gate`.
3. **Promotion & Consent Chain**:
   - Promotions require exact 40-hex commit SHAs, matching same-ticket writer `DISPATCH` + `RECEIPT`, pre-review ledger provenance, Full-host cross-family independence (`author_family != reviewer_family`), verified wave `--no-ff` membership (`git merge-tree --write-tree`), exact-case promotion target allowlisting, and compare-and-swap `git update-ref`.
   - Protected branches, `.refinery/**` diffs, anchor drift, and anchor recovery each require an explicit, operation-specific `USER_DECISION` (`decision=APPROVE action=<action>`) with latest-wins revocation.
   - `flow.py land` merges approved commits only by script (each merge commit holds the `git merge-tree --write-tree` tree of its two parents and is built without a working tree, refusing any conflict or `generated_globs` path, with nothing edited by hand) and reaches the target only through `slots.py gate` and `slots.py promote`, so each merge commit still passes the `git merge-tree --write-tree` check above.
4. **Known OS-Level Boundary**:
   - On a single-user workstation where candidate test processes run under the same OS user account as the Lead, `refinery-kit` provides **tamper detection** (fail-closed refusal on state/hook/ref mutation), not kernel-level sandboxing. For untrusted third-party code, run gates inside an isolated container or VM.

## Known limits

- `slots.py prepare` (which `flow.py start` and `fix` run) checks a slot out with git's defaults, so an ignored file in the slot can be replaced by a tracked file of the base.
- `flow.py submit` checks the slot before and after the fast check; untracked files that appear in between are not part of the commit and are ignored.
- If the process dies between preparing a slot and recording the dispatch (`flow.py start` or `fix`), the slot stays reserved until `flow.py stop`.
- Cleanliness checks follow the repository's git configuration; `status.showUntrackedFiles=no` hides untracked files from them.
- After a squash merge on a host, reset the local target branch to the host's branch and rerun `slots.py init`; `prepare` then refuses a slot whose commit the squash replaced and no other branch holds, until `slots.py prepare SLOT --base <target> --force-reset-unpromoted` resets it.
- Merges that need conflict work or regeneration of `generated_globs` files use the hand-driven wave path ([escalation.md](skills/refinery/references/escalation.md) §3); `flow.py land` refuses them.

## Reporting a Vulnerability

Please report security issues privately via GitHub Security Advisories on the repository rather than opening a public issue.
