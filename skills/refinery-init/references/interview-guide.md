# `refinery-init` Interview Guide (≤8 Questions)

Keep the interview to **one concise message** covering only unresolved decisions. Never exceed 8 questions. Auto-skip any question already answered by CLI arguments (`--team`, `--private`, `--update`) or unambiguous repository facts.

## Question Decision Tree

| # | Topic | Auto-Skip Condition | Recommended Default |
| :-: | :--- | :--- | :--- |
| 1 | **Mode** (`team` vs `private`) | User passed `--team` or `--private`, or `--update` preserves existing `config.json` mode | `team` for owned repos; `private` when you cannot commit `.refinery/` |
| 2 | **Worktree placement** | No `has_primary_node_modules` AND zero unproven `scanner_collisions` AND `team` mode | `../<repo>-refinery-worktrees` when `<primary>/node_modules` exists or a scanner collision cannot be excluded; otherwise `.refinery/worktrees` |
| 3 | **Integration branch** | User specified branch or `--update` keeps current topology | `<default_branch>` for simple repos; dedicated `dev`/`integration` branch for multi-stage milestone repos |
| 4 | **Worker slots** | User specified count or `--update` keeps current slots | `["w1", "w2"]` (+ fixed `staging`) |
| 5 | **Fast check & Gate commands** | User explicitly supplied both commands | Use commands discovered from `package.json`/`pyproject.toml`/`Cargo.toml`/`go.mod`/`Makefile`/CI; suggest a `gate_success_regex` (e.g., `passed\|PASS\|ok`) so 0-test exit-0 runs cannot pass silently |
| 6 | **Exclusive lock** | Small pure-software repo with fast isolated tests (confirm `null` alongside Q5) | `null` (or `"heavy"` for single-GPU, heavy native compiler, or hardware bench) |
| 7 | **No-fast-path & Generated globs** | User explicitly confirmed globs | Discovered lockfiles/codegen in `generated_globs`; auth/migrations/schemas/CI in `no_fast_path_globs` (runner configs auto-join `gate_definition_globs`) |
| 8 | **Post-prepare hook** | No setup script or env template discovered | `null` (only configure if fresh worktrees need deterministic bootstrap; ignore linked symlinks/junctions in `.gitignore` without a trailing `/`) |

## Re-Run (`--update`) Rules
- Inspect existing `.refinery/config.json` and `.refinery/.manifest.json` via `discover.py`.
- Only ask about fields the user wants to change or newly introduced schema defaults.
- Never silently overwrite files whose SHA-256 differs from `.manifest.json`; display the unified diff and require explicit `--replace <filename>` per customized file.
- If `.refinery/state/QUEUE.json` exists with active leases (`IN_PROGRESS`/`PINNED`), `render.py` refuses topology changes (`worker_slots`, `integration_branch`, `default_branch`, `worktrees_dir`, `mode`) until all slots are `IDLE`.
