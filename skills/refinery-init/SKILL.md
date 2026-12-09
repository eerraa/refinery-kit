---
name: refinery-init
description: Scaffolds or safely updates a repository-local .refinery/ multi-agent workflow kit via automated repo discovery, a bounded interview, and diff preview. Invoke explicitly when setting up or updating refinery orchestration in a Git repository.
license: MIT
disable-model-invocation: true
argument-hint: "[--team | --private] [--update]"
---

# Refinery Initializer (`refinery-init`)

Scaffold or safely update a repository's `.refinery/` workflow kit with **Inversion** (discovery, interview and diff preview before any write) and **Generator** (fact-grounded templates, hard caps, zero placeholders).

## Hard Invariants (NEVER)
- **No premature writes**: Never create or modify any file, `.gitignore`, or `info/exclude` entry before completing (1) `discover.py`, (2) the bounded interview (≤7 questions), and (3) presenting the full `render.py --dry-run` unified diff and receiving explicit user approval.
- **Config-only boundary**: Never create or modify `.refinery/state/`, `QUEUE.json`, `MERGE_LEDGER.jsonl`, or Git worktrees. Runtime state and worktrees are initialized exclusively by the `refinery` skill (`slots.py init`).
- **Safe re-run (`--update`)**: Never silently overwrite user-customized `.refinery/*.md` files (protected via `.refinery/.manifest.json` hashes) and never change slot/branch topology while `.refinery/state/QUEUE.json` has any active (`IN_PROGRESS`/`PINNED`) lease.
- **Zero placeholders & strict caps**: Never emit `TODO`, `TBD`, `FIXME`, or `<fill-in>`. Generated `.refinery/profile.md` must be ≤100 lines and `.refinery/worker-envelope.md` must be ≤40 lines.
- **Zero personal leakage**: Never write personal absolute paths, private model slugs, or subscription settings into `.refinery/` (those belong in Layer 3 `~/.config/refinery/roster.json`). The scripts check only home-directory paths and only in `team` mode.
- **Passive context hygiene**: Never dump workflow prose into `AGENTS.md` or `CLAUDE.md`. Offer at most a 2-line optional pointer in `team` mode only if the user explicitly opts in.
- **Bare repo guard**: If `discover.py` reports a bare repository, stop unless the user supplies an explicit `--primary <checkout-path>`.

## Phase 1 — Automated Discovery (Read-Only)
The kit scripts require host Python 3.10 or later for projects in any language.

1. Run `discover.py` against the target repository (do not load the script source into context; inspect its compact JSON stdout only):
   ```bash
   python3 "<skill-dir>/scripts/discover.py" --repo "<target-repo>" --json
   ```
   *(On Windows, use `py -3` if `python3` is unavailable.)*
2. Inspect the JSON output for:
   - `git_ok` (must be Git ≥ 2.38), `is_bare`, `primary_checkout`, `default_branch`, `current_branch`, `tracked_refinery_files`, `existing_refinery`.
   - Detected stacks, `fast_candidates`, `gate_candidates`, and CI hints. Discovery reads Makefiles and reports `build_steps` and `gate_definition_globs` for Make, CMake, and meson.
   - `submodules` flags a root `.gitmodules` file. Fresh gate worktrees have no initialized submodules. If the build needs them, initialize them in `post_prepare` or the gate script.
   - Detected `scanner_collisions` and `has_primary_node_modules` (if present, read [references/scanner-collisions.md](references/scanner-collisions.md) before Q2).
   - Existing `AGENTS.md` / `CLAUDE.md`.

## Phase 2 — Minimal Interview (≤7 Questions, Auto-Skip Proven Facts)
Read [references/interview-guide.md](references/interview-guide.md) when clarifying defaults or edge cases. Ask **only** the unanswered questions below in one concise batch (≤7 total; skip any already settled by user flags or unambiguous discovery):
1. **Tracking mode**: `team` (commit `.refinery/` except `state/` & local `worktrees/`) vs `private` (exclude `.refinery/` via `git rev-parse --git-path info/exclude`; refused if `.refinery/` is already tracked).
2. **Worktree placement** *(ask when `has_primary_node_modules` is true, `scanner_collisions` are unproven, or `mode == private` with colliding tools)*: sibling `../<repo>-refinery-worktrees` + harness extra-dir guidance (recommended for JS/TS with `<primary>/node_modules` or unexcludable scanners) vs nested `.refinery/worktrees`.
3. **Integration branch**: promote directly onto `<default_branch>` or a dedicated integration branch (e.g., `dev`)?
4. **Worker slot count**: number of parallel worker slots (`w1..wN`, default `2`).
5. **Checks, gate & routing**: confirm the gate command or script, required test count pattern, and optional success and skip patterns. Offer a `policy` (light or strict by default, strict path globs; keys in `render.py --help`). A light default needs a fast command; otherwise it is optional while the gate runs at submit. Read [Checks and test evidence](references/interview-guide.md#checks-and-test-evidence) for the timeout, command form, several steps and patterns.
6. **Exclusive heavy/bench lock**: none (default) or a named exclusive lock (e.g., `heavy-build`, `gpu-bench`)?
7. **Optional bootstrap hook**: none (default) or relative path under `.refinery/hooks/post_prepare.*` for post-checkout slot setup (venv/env link)?

## Phase 3 — Diff Preview & Verified Render
1. Assemble the confirmed answers JSON file (in OS temp dir or pipe via `--answers -`) and run **dry-run preview** first:
   ```bash
   python3 "<skill-dir>/scripts/render.py" --repo "<target-repo>" --answers "<answers.json>" --dry-run [--update]
   ```
2. Show the user the full unified diff preview, including `.refinery/.gitignore` (`team`) or the exact `info/exclude` managed block (`private`), preserved customized files (`--update`) and the emitted `plan_hash`.
3. Wait for explicit user approval. If the user asks to overwrite a customized file during `--update`, re-run `--dry-run --update --replace <filename>` so the approved diff matches byte-for-byte.
4. On explicit approval, execute apply bound to the previewed `plan_hash`:
   ```bash
   python3 "<skill-dir>/scripts/render.py" --repo "<target-repo>" --answers "<answers.json>" --apply --plan-hash "<hash>" [--update] [--replace <file>...]
   ```
5. Report created/updated files, any scanner exclusion or harness extra-dir steps needed, and instruct the user to invoke `/refinery` to initialize runtime state/worktrees and run the workflow. In `team` mode, have the user commit `.refinery/` on the current branch first. If `~/.config/refinery/roster.json` (or `$REFINERY_USER_CONFIG`) does not exist (existence check only — never write it), note that `/refinery`'s first run will list enabled models and ask for each model's family and the user's preferred `workers`/`reviewers` priority order, or the user can create it manually anytime.
