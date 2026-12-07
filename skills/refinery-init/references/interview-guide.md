# `refinery-init` Interview Guide (≤7 Questions)

Keep the interview to **one concise message** covering only unresolved decisions. Never exceed 7 questions. Auto-skip any question already answered by CLI arguments (`--team`, `--private`, `--update`) or unambiguous repository facts.

## Question Decision Tree

| # | Auto-Skip Condition | Recommended Default |
| :-: | :--- | :--- |
| 1 | User passed `--team` or `--private`, or `--update` preserves existing `config.json` mode | `team` for owned repos; `private` when you cannot commit `.refinery/` |
| 2 | No `has_primary_node_modules` and zero unproven `scanner_collisions` and `team` mode | `../<repo>-refinery-worktrees` when `<primary>/node_modules` exists or a scanner collision cannot be excluded; otherwise `.refinery/worktrees` |
| 3 | User specified branch or `--update` keeps current topology | `<default_branch>` for simple repos; dedicated `dev`/`integration` branch for multi-stage milestone repos |
| 4 | User specified count or `--update` keeps current slots | `["w1", "w2"]` |
| 5 | User confirmed commands and test evidence | Use a discovered gate command and confirm how it counts tests. The fast command is optional while the gate runs at submit. |
| 6 | Small pure-software repo with fast isolated tests (confirm `null` alongside Q5) | `null` (or `"heavy"` for single-GPU, heavy native compiler, or hardware bench) |
| 7 | No setup script or env template discovered | `null` (only configure if fresh worktrees need deterministic bootstrap; ignore linked symlinks/junctions in `.gitignore` without a trailing `/`) |

## Checks and test evidence

The kit scripts require Python 3.10 or later on the host for projects of any language. Discovery reads Makefiles, `CMakeLists.txt`, and `meson.build` at the root and one level down. It skips a subdirectory's build file when the root has a file for the same tool. Use `build_steps` for the ordered commands from the repository root, and include the discovered `gate_definition_globs` in the review evidence. A true `submodules` field flags a root `.gitmodules` file. Fresh gate worktrees have no initialized submodules, so initialize any the build needs in the `post_prepare` hook or the gate script.

Plain CMake steps name no generator. On Windows, confirm that the configure step works with the installed toolchain or add `-G <generator>`. With only MinGW installed, `cmake -S . -B build` can fail with `CMAKE_C_COMPILER not set`.

When `checks.gate_at_submit` is absent or `true`, submit runs the isolated gate. Set it to `false` to run only the trusted `checks.fast_cmd` in the slot. The fast check must preserve tracked files and HEAD. Other values are refused. Supply a fast command when `checks.gate_at_submit` is false, or optionally when the gate runs at submit. Omit `fast_cmd` on update to inherit it, or use null or blank text to clear it when the gate runs at submit. Set `gate_timeout_seconds` to about twice the measured time for a cold build and test. `checks.gate_timeout_seconds` (default 900) applies separately to the gate command and each `post_prepare` invocation in gates, slot preparation (including start and fix) and slot creation by `slots.py init`. Commands run without a shell, and setup rejects standalone operators (`&&`, `||`, `|`, `;`, `&`, `>`, `>>`, `<`), even when quoted. For several steps, set `checks.gate_script` to a `.py` wrapper under `.refinery/hooks/` that runs them in order and propagates failures. This also works on Windows without `sh`.

Optional `gate_success_regex` matches a known success line, for example `^(?:OK|PASS)$` when the runner prints one of those lines. Confirm the required `gate_count_regex` with one cold run with tests registered (must pass with a positive count) and one run with no tests registered (must fail). If the runner supports skipping, also run with every test skipped. That run must fail, or tell the user the chosen pattern counts skipped tests. Both patterns match the combined gate output in multiline mode. With one capture group for a numeric summary, the last match must capture a non-negative integer. With no groups, the number of matches is the count. Invalid count patterns and missing or invalid captures fail the gate. The gate requires a positive count. A zero count fails with `no tests ran` even when the exit code and success regex pass. For Python's unittest, `^Ran ([0-9]+) tests? in ` is a summary pattern that counts skipped tests.

For CTest, include `--no-tests=error --output-on-failure` and use a no-group pattern for individual passed-test lines, such as `^[ \t]*[0-9]+/[0-9]+[ \t]+Test[ \t]+#[0-9]+:.*[ \t]Passed\b`. An all-skipped run still prints an `out of N` summary. If the runner prints no usable line, use a project wrapper as `checks.gate_script` to run the tests and emit a count from the runner's results.

The flat answers `gate_count_regex` and `skip_regex` render under `checks` and carry forward on `--update` when omitted. Setup requires a nonblank count pattern on fresh renders and updates. Bootstrap and strict preflight both require the pattern. When the gate command runs with the count regex absent, null or blank, it fails with `test count unknown: set checks.gate_count_regex`. Adding a pattern changes the config digest. An explicit null or blank count answer fails even if the config has a pattern. Blank skip patterns render as null. Set `skip_regex` for project-specific skip or disable markers in review briefs. With `checks.skip_regex` absent, null or blank, the defaults match `skip`, `xfail`, `expectedfailure`, `#if 0`, the `DISABLED_` prefix and the CTest properties `DISABLED` and `WILL_FAIL`, case-insensitively. Preflight refuses invalid patterns.

## Re-Run (`--update`) Rules
- Inspect existing `.refinery/config.json` and `.refinery/.manifest.json` via `discover.py`.
- Only ask about fields the user wants to change or newly introduced schema defaults.
- Never silently overwrite files whose SHA-256 differs from `.manifest.json`; display the unified diff and require explicit `--replace <filename>` per customized file.
- If `.refinery/state/QUEUE.json` exists with active leases (`IN_PROGRESS`/`PINNED`), `render.py` refuses topology changes (`worker_slots`, `integration_branch`, `default_branch`, `worktrees_dir`, `mode`) until all slots are `IDLE`.
