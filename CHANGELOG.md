# Changelog

All notable changes to `refinery-kit` are documented in this file.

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
