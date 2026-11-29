# Changelog

All notable changes to `refinery-kit` are documented in this file.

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
