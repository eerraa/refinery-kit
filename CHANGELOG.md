# Changelog

All notable changes to `refinery-kit` are documented in this file.

## [1.3.0]

### Added
- **Verified writer receipt command (`skills/refinery/scripts/slots.py`, `_state.py`, `_git.py`, `SKILL.md`, `references/adapters/t3-code.md`)**: Added `slots.py receipt <slot> --task-id <id> --worker-sha <sha>` to check a writer `READY` receipt under `.cp.lock` (lease, latest writer `DISPATCH`, slot `HEAD` and branch, clean slot and primary checkouts, base ancestry with new commits, and `generated_globs` outside `staging`) before recording `RECEIPT` through the same append path as `cp.py` without mutating state on refusal; `slots.py prepare` now owns the lease `base_sha` and `branch` fields (stored on `--reserve`, removed on every transition to `IDLE`, and refused by `cp.py set slot:<s>`); `git_diff_names_no_renames` passes `--ignore-submodules=none` so `receipt` and `promote` include changed submodule gitlinks regardless of `diff.ignoreSubmodules` or `.gitmodules` ignore settings.
- **Enforced per-ticket rework budget (`skills/refinery/scripts/_review.py`, `_state.py`, `references/review.md`, `SKILL.md`)**: Added `REWORK_BUDGET = 2` and `rework_units(rows, ticket)` in `_review.py` returning `(units, spare_grants)` within the ticket's current post-`PROMOTE` window, counting writer `DISPATCH`es after the ticket's first writer `RECEIPT` and review `DISPATCH`es on a `review_sha` under `REWORK`, with each unit beyond `2` consuming one prior unused owner grant; `_state.py` refuses any unit `DISPATCH` when two or more units are recorded and no grant is spare without mutating `QUEUE.json` or `MERGE_LEDGER.jsonl` unless an explicit owner `USER_DECISION` (`decision=APPROVE`, `action=rework-past-cap`) grants one more unit.
- **Flow driver (`skills/refinery/scripts/flow.py`, `slots.py`, `references/flow.md`, `SKILL.md`, `SECURITY.md`)**: Added `flow.py` with verbs `plan`, `start`, `submit`, `review`, `verdict`, `fix`, `stop` and `next` that carry one change from a validated contract (`<state>/contracts/<change>.json`) to an approved commit, derive the change's state only from the ledger rows they mark with `flow`, refuse a verb outside its state with the allowed verb, and record `DECISION`, `DISPATCH`, `RECEIPT`, `REVIEW` and `BLOCKED` rows that `slots.py gate` and `promote` accept unchanged; `submit` applies every `slots.py receipt` check plus scope, required-test and trusted `checks.fast_cmd` checks, and `verdict` accepts only a review file that answers every asked id for the submitted commit; a reviewer's findings (`location`, `trigger`, `consequence`) are numbered `F1`, `F2`, ... and each one the Lead does not `--dismiss` with a reason makes the verdict `REWORK`, the fix brief lists them, and the second review asks the failed criteria and blocking findings again by id against the difference from the commit the first review read. `slots.py` `cmd_receipt` gained two keyword hooks for `flow.py`; its command line is unchanged.

### Changed
- **Typed provenance fields at entry and ledger read (`skills/refinery/scripts/_state.py`, `_review.py`, `SKILL.md`)**: Require text values (`key=value`) for provenance text fields (`ticket`, `task_id`, `role`, `model`, `slot`, `status`, `verdict`, `harness`, `lead_model`, `candidate_sha`, `worker_sha`, `review_sha`) and JSON booleans (`key:=true` or `key:=false`) for flag fields (`lead_fast_path`, `family_independent`) on every `cp.py` event append before reading or mutating state; any stored `RUN_START`, `DISPATCH`, `RECEIPT`, or `REVIEW` row (or non-object row) in `MERGE_LEDGER.jsonl` that is not well-formed refuses reviews and promotions until the row is corrected.

## [1.2.3] - 2026-11-30

### Fixed
- **Review-chain persistence across `RUN_START` (`skills/refinery/scripts/_review.py`, `references/review.md`, `references/escalation.md`)**: Resolve the latest `REVIEW` for `(ticket, candidate_sha)` across the full ledger under its preceding `RUN_START` and allow chain rows from earlier runs, while ignoring rows without a preceding `RUN_START`, keeping cross-run `REWORK` invalidation, and requiring every chain row and the `REVIEW` to be under Full runs so degraded approvals never carry `family_independent=true` into a Full run.
- **Writer author-family union and `role=evidence` (`skills/refinery/scripts/_review.py`, `_state.py`, `SKILL.md`, `references/review.md`)**: Compute independence (delegated and Lead fast-path) against the union of model families across all writer `DISPATCH`/`RECEIPT` pairs at `(ticket, candidate_sha)` (keeping `author_family` as the earliest writer's family, recording sorted `author_families` when multiple families exist, and refusing empty models), and add `role=evidence` for check-only runs that bind/release slot leases without counting as an author, reviewer, writer metric, or rework round.
- **Read-only startup warning for unpromotable approvals (`skills/refinery/scripts/check.py`)**: In `--strict` mode, emit one warning (never an error) per unpromoted `QUEUE.json` ticket with a full-SHA `approved_sha` whose review chain fails promote-path validation, and emit one warning without crashing when `MERGE_LEDGER.jsonl` is missing or unreadable, using unlocked reads only.
- **Verdict-status enforcement on review receipts (`skills/refinery/scripts/_state.py`, `_review.py`, `SKILL.md`, `references/review.md`)**: Require new review `RECEIPT` statuses to begin with `APPROVED`, `REWORK`, `BLOCKED`, `CANCELLED`, or `FAILED` (matching `review_sha` when supplied) and require delegated `REVIEW` appends to match the reviewer `RECEIPT` status token, without rewriting or re-validating stored rows on load; on the promote path, `APPROVED` still requires an `APPROVED` receipt and a non-`APPROVED` latest verdict is refused before any `REWORK` receipt-status check.
- **Exact `REVIEW` `task_id` matching (`skills/refinery/scripts/_review.py`)**: A `REVIEW` `task_id` is compared exactly without stripping, so a value with surrounding spaces no longer matches its `DISPATCH`.

## [1.2.2] - 2026-11-29

### Fixed
- **T3 Code `target.options` object schema alignment (`skills/refinery/assets/sample-roster.json`, `refinery/SKILL.md`, `t3-code.md`, `refinery-council/SKILL.md`, `tests/test_packaging_and_triggers.py`)**: Aligned T3 roster `options` and dispatch instructions with the live `delegate_task` input schema (`{"<key>": "<val>"}` / `{}` object instead of `[{"id","value"}]` array), with a fallback note to convert legacy arrays when needed, and pinned dict validation in `test_packaging_and_triggers.py`.
- **T3 host-policy alignment for absent-roster discovery (`refinery/SKILL.md`, `t3-code.md`)**: Start from the single `orchestrator_capabilities` call and report `omittedModels` counts, running targeted `search` calls only if host policy permits or the user asks to browse omitted models (resolving tension with T3's once-per-thread host instruction). Also quoted `model="<m>"` in `SKILL.md`'s `DISPATCH` example for model IDs containing spaces (e.g., `Vertex AI/gemini-4-neon`).

## [1.2.1] - 2026-11-29

### Fixed
- **Model-family inference for multi-family wrappers (`skills/refinery/scripts/_review.py`)**: `infer_family()` now classifies the final `/` model component first with word-boundary token checks (including `gemma`, `devstral`, `codestral`, and strict `o1`/`o3`/`o4` boundaries) and falls back only to the immediately preceding single-vendor namespace, removing the multi-family `antigravity/` wrapper mapping that could misattribute `antigravity/claude-*` as `google` and preventing wrapper names like `ollama/` or `codex/` from overriding the model family. *(Upgrade note: in-flight `APPROVED` reviews whose recomputed family becomes equal or `unknown` may be rejected on promote and require a fresh cross-family re-review.)*
- **T3 `orchestrator_capabilities` short-list handling (`skills/refinery/SKILL.md`, `t3-code.md`, `refinery-council/SKILL.md`)**: Clarified that omitted catalog models (`omittedModels`) are not unavailable during dispatch (only a `delegate_task` error counts as an outage), and during absent-roster drafting inspect all `canRunChildTask: true` providers (including multi-family wrappers like `pi` and `antigravity`) with bounded per-family `search` calls while flagging `unknown`-family IDs (e.g., Pi `default`) as ineligible.
- **Other-host & no-delegation-tool fallback (`skills/refinery-council/SKILL.md`, `README.md`)**: Scoped `roster.json` reading to active T3 Code / Paseo hosts, added an explicit rule for non-listed hosts (e.g., Cursor, OpenCode, standalone Pi with a subagent extension) to require fresh-context same-working-tree delegation or `STOP` before editing if no delegation tool exists, and qualified `README.md`'s 5-host `STOP` note to `/refinery`.

### Changed
- **Regression tests (`tests/test_cp_and_metrics.py`, `tests/test_packaging_and_triggers.py`)**: Added `TestInferFamily` unit coverage plus an end-to-end `cp.py` review-chain check refusing `antigravity/claude-opus-5-5` vs `anthropic/claude-opus-5-5` as same-family (`claude`), and pinned `omittedModels`, `canRunChildTask`, and `no delegation tool` guardrails.

## [1.2.0] - 2026-11-29

### Changed
- **Universal priority-ordered Layer 3 roster (roster `schema_version: 2`)**: Replaced fixed singular role keys (`worker`, `reviewer`, `reviewer_alt`) and redundant `quota_priority` in `skills/refinery/assets/sample-roster.json` with priority-ordered `workers` and `reviewers` arrays plus optional single `integrator`/`research` entries (supporting 2, 3, or more model families cleanly; `reviewers` inherits `workers` if omitted, and council-only users can provide only `reviewers`). Legacy roster v1 remains read-only compatible.
- **Manual-first roster onboarding**: Updated `skills/refinery/SKILL.md` (plus `t3-code.md` and `paseo.md`) so `/refinery` never auto-picks models when a roster is missing — instead it lists enabled models by family with exact option keys, asks the user once for their preferred `workers`/`reviewers` order, and writes only after explicit approval. Added read-only setup hints to `skills/refinery-init/SKILL.md` and `skills/refinery-council/SKILL.md`, and documented direct manual tuning in `README.md`.
- **Stronger roster & council packaging tests (`tests/test_packaging_and_triggers.py`)**: Validated `sample-roster.json` against `_review.infer_family` (exact host entry shapes, v2 arrays, no legacy keys, verified cross-family pairing) and pinned `skills/refinery-council/SKILL.md` at ≤60 lines.

## [1.1.0] - 2026-11-29

### Added
- **Third standalone Markdown-only skill `skills/refinery-council/`**: Lightweight ad-hoc multi-agent protocol for ordinary edits where the Lead writes code directly and uses peers for 1–2 round committee debates or post-edit advisor verification against uncommitted changes (`git status --porcelain --untracked-files=all` + `git diff HEAD`), reading `~/.config/refinery/roster.json` read-only with zero `.refinery/` ceremony or scripts. Uses narrow implicit triggering by default with negative boundaries, a fixed non-delegating participant brief line, and explicit-only opt-out instructions for Claude Code, Codex CLI, and Antigravity.
- **Cross-skill isolation guard**: Added `refinery-council` prohibition inside `refinery/SKILL.md`'s Zero-Edit Lead NEVER invariant so active `/refinery` runs retain exclusive escalation ownership.
- **Packaging & guardrail tests**: Extended `tests/test_packaging_and_triggers.py` to auto-discover all skills under `skills/`, verify byte-identical `LICENSE` across root and all 3 skills, verify the exact 3-file standalone Markdown-only package, and pin `refinery-council`'s negative boundaries, full participant brief line, and fresh-context / same-working-tree dispatch tokens.

### Changed
- **Pre-run dirty gate diagnostics (`skills/refinery/scripts/_gate.py`)**: Include up to 3 sample dirty paths (capped at 400 characters) in the `isolated gate worktree not clean` error message, and note trailing-`/` symlink ignore behavior in `skills/refinery-init/references/interview-guide.md`.

### Fixed
- **POSIX symlink `.gitignore` in CI (`tests/test_slots.py`)**: Dropped the trailing `/` from `linked_sdk` in `.gitignore` so POSIX Git ignores directory symlinks the same way Windows Git ignores NTFS junctions (verified on Linux; targets macOS CI as well).

## [1.0.0] - 2026-11-29

Initial public release of `refinery-kit` under the MIT License.

### Added
- **Two standalone `agentskills.io` skills** (`skills/refinery-init/` and `skills/refinery/`), each 100% self-contained with zero cross-skill imports, bundled MIT `LICENSE`, and Python 3.10+ standard-library-only scripts.
- **5 supported targets (fail-closed)**:
  - Full Orchestrator Mode (`family_independent=true`): **T3 Code** (0-hop inline hard invariants) and **Paseo**.
  - Degraded Single-Harness Mode (`family_independent=false`, no Lead fast-path): **Claude Code**, **Codex CLI**, and **Antigravity**.
- **Enforced v1 control plane** (`control_plane: "refinery"`, `schema_version: 1`) with atomic JSON writes, byte-0 file locks (`msvcrt`/`fcntl`), auto-binding `task_id` on writer `DISPATCH`, auto-releasing writer leases on `RECEIPT`, symlink/junction-safe `details/` updates, and clean `QUEUE.archive.json` separation.
- **Isolated gate & promotion engine**:
  - Short `<worktrees_dir>/.g-<8hex>` detached gate worktrees (Windows path-length safe).
  - Non-recursive Windows NTFS junction / POSIX symlink cleanup with `lstat` identity pinning.
  - Pre-resume Windows Job Object (`CREATE_SUSPENDED` + `AssignProcessToJobObject`) and POSIX process-group timeout reaping.
  - Sanitized gate environment stripping common secret/token variables.
  - Control-plane & Git hook/config/ref tamper verification under `.gate.lock`.
  - Exact-case promotion target allowlist, `--no-renames -z` governance diff guard, `git merge-tree --write-tree` wave verification, non-colliding untracked file preservation on checked-out targets, and compare-and-swap `git update-ref` with crash-recovery journaling (`check.py --reconcile`).
- **Repository discovery & safe template renderer** (`refinery-init`): stack detection, Node/TS/Jest/Vitest/ESLint/Pytest/Docker scanner-collision detection with sibling worktree recommendation, custom nested `worktrees_dir` ignore management, and `.manifest.json` customization-preserving `--update`.
