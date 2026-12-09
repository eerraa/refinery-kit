# `refinery-init` Interview Guide (≤7 Questions)

Keep the interview to **one concise message** covering only unresolved decisions. Never exceed 7 questions. Auto-skip any question already answered by CLI arguments (`--team`, `--private`, `--update`) or unambiguous repository facts.

## Question Decision Tree

| # | Auto-Skip Condition | Recommended Default |
| :-: | :--- | :--- |
| 1 | User passed `--team` or `--private`, or `--update` preserves existing `config.json` mode | `team` for owned repos; `private` when you cannot commit `.refinery/` |
| 2 | No `has_primary_node_modules` and zero unproven `scanner_collisions` and `team` mode | `../<repo>-refinery-worktrees` when `<primary>/node_modules` exists or a scanner collision cannot be excluded; otherwise `.refinery/worktrees` |
| 3 | User specified branch or `--update` keeps current topology | `<default_branch>` for simple repos; dedicated `dev`/`integration` branch for multi-stage milestone repos |
| 4 | User specified count or `--update` keeps current slots | `["w1", "w2"]` |
| 5 | User confirmed commands and test evidence | Use a discovered gate command and confirm how it counts tests. A fast command is optional while the gate runs at submit; a light `policy` requires it (`render.py --help` lists its keys). |
| 6 | Small pure-software repo with fast isolated tests (confirm `null` alongside Q5) | `null` (or `"heavy"` for single-GPU, heavy native compiler, or hardware bench) |
| 7 | No setup script or env template discovered | `null` (only configure if fresh worktrees need deterministic bootstrap; ignore linked symlinks/junctions in `.gitignore` without a trailing `/`) |

## Checks and test evidence

The kit scripts require host Python 3.10 or later for projects in any language. Discovery reads Makefiles, `CMakeLists.txt`, and `meson.build` at the root and one level down. It skips a subdirectory's build file when the root has a file for the same tool. Use `build_steps` for ordered commands from the repository root and include discovered `gate_definition_globs` in review evidence. A true `submodules` field flags a root `.gitmodules` file. Fresh gate worktrees have no initialized submodules, so initialize any the build needs in the `post_prepare` hook or the gate script.

Plain CMake steps name no generator. On Windows, confirm that the configure step works with the installed toolchain or add `-G <generator>`. With only MinGW installed, `cmake -S . -B build` can fail with `CMAKE_C_COMPILER not set`.

Unless `checks.gate_at_submit` is `false` or the lane is light, submit runs the isolated gate. Set it to `false` to run only the trusted `checks.fast_cmd` in the slot. The fast check must preserve tracked files and HEAD. Other values are refused. Supply `fast_cmd` when `checks.gate_at_submit` is false. On update, omit `fast_cmd` to inherit it. Use null or blank text to clear it when submit runs the gate. Set `gate_timeout_seconds` to about twice the measured cold build and test time. `checks.gate_timeout_seconds` (default 900) applies separately to the gate command and each `post_prepare` invocation in gates, slot preparation (including start and fix) and slot creation by `slots.py init`. Commands run without a shell, and setup rejects standalone operators (`&&`, `||`, `|`, `;`, `&`, `>`, `>>`, `<`), even when quoted. For several steps, set `checks.gate_script` to a `.py` wrapper under `.refinery/hooks/` that runs them in order and propagates failures. This also works on Windows without `sh`.

Optional `gate_success_regex` matches a known success line, e.g. `^(?:OK|PASS)$` if the runner prints `OK` or `PASS`. Confirm the required `gate_count_regex` with a runner in an existing environment or saved runner output. Check a cold run with tests registered (must pass with a positive count) and a run with no tests registered (must fail). If the runner supports skipping, check an all-skipped run. If it passes, tell the user the pattern counts skipped tests. Report each unconfirmed case to the user. If counting groups of checks instead of test cases, tell the owner the counted unit and that the pattern cannot see skips within groups. Both patterns match combined gate output in multiline mode. For numeric summaries with one capture group, the last match must capture a non-negative integer. Without groups, matches give the count. Invalid count patterns and missing or invalid captures fail the gate. The gate requires a positive count. Zero count fails with `no tests ran` even when exit code and success regex pass. For Python's unittest, the summary pattern `^Ran ([0-9]+) tests? in ` counts skipped tests.

For CTest, include `--no-tests=error --output-on-failure` and use a no-group pattern for individual passed-test lines, such as `^[ \t]*[0-9]+/[0-9]+[ \t]+Test[ \t]+#[0-9]+:.*[ \t]Passed\b`. An all-skipped run still prints an `out of N` summary. If the runner prints no usable line, use a project wrapper as `checks.gate_script` to run tests and emit a count from the runner's results.

Flat answers `gate_count_regex` and `skip_regex` render under `checks` and carry forward if omitted on `--update`. Setup requires a nonblank count pattern on fresh renders and updates. Bootstrap and strict preflight both require the pattern. The gate command fails with `test count unknown: set checks.gate_count_regex` if the count regex is absent, null or blank. Adding a pattern changes the config digest. An explicit null or blank count answer fails even with a configured pattern. Blank skip patterns render as null. Set `skip_regex` for project-specific skip or disable markers in review briefs. With `checks.skip_regex` absent, null or blank, defaults match `skip`, `xfail`, `expectedfailure`, `#if 0`, the `DISABLED_` prefix and CTest properties `DISABLED` and `WILL_FAIL`, case-insensitively. Preflight refuses invalid patterns.

## Re-Run (`--update`) Rules
- Inspect existing `.refinery/config.json` and `.refinery/.manifest.json` via `discover.py`.
- Ask only about fields the user wants changed or newly introduced schema defaults.
- Never silently overwrite files whose SHA-256 differs from `.manifest.json`; display the unified diff and require explicit `--replace <filename>` per customized file.
- If `.refinery/state/QUEUE.json` exists with active leases (`IN_PROGRESS`/`PINNED`), `render.py` refuses topology changes (`worker_slots`, `integration_branch`, `default_branch`, `worktrees_dir`, `mode`) until all slots are `IDLE`.
