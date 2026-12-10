---
name: refinery-next
description: Leads an explicitly requested goal across research, editing, or development with evidence and resumable local task history.
license: MIT
allowed-tools: Bash(python -B .claude/skills/refinery-next/scripts/task.py *)
---

# Refinery

Use the workspace the user authorized. Work small requests directly. Delegate when independent work or a fresh assessment justifies it. An assigned worker or reviewer does its own assignment and returns its evidence to its Lead.

**Start.** Run `python -B <this-skill>/scripts/task.py --workspace <workspace> start --goal "…" --target "…"`. In a staged Claude project use the project-relative script path from the project root. Keep the returned task ID and generation. This call detects existing project governance before writing. On `legacy`, follow the installed repository workflow and its protection rules. On `ambiguous`, inspect the reported workspace before mutating it. If durable storage is unavailable, report that limit. On a request to continue or a lost start response, use `status` before starting again.

**Work.** Follow the latest user goal and the project's permissions. Check the actual artifact, sources, calculations or test outputs. Separate review is required when the user or project requires it. Pass `--require-review` at start in that case. Otherwise choose review based on the work. A fresh read-only context in the same subscription can review a candidate sequentially. Record which context actually reviewed it. When a required review cannot run, continue independent work and leave that acceptance open.

**Finish.** Call `… finish TASK GENERATION "result" --file PATH` for the file you verified (repeat for several). For an observation with no file, use `--basis "source and observation"`. Then deliver the result, evidence and any unresolved work. A short task normally needs just start and finish. For Git integration, apply the repository's required tests and approvals to the exact integrated tree and update the expected previous ref conditionally. A task receipt alone grants no permission to publish or merge.

**Long work.** Use the following operations only when needed. After the script path and optional workspace, commands take the task ID and current generation. `--help` lists their arguments. File arguments are absolute or relative to the reported primary workspace.

- `note TASK GEN "decision and evidence" --next "next action"` records progress; add `--issue ID` for a blocking finding and `--resolved` when its evidence is verified. Save durable project decisions in the project's usual document.
- Before dispatch or an external effect, record `intent TASK GEN KEY local|external|review "action"`. For local writers use the returned unique attempt location for a fresh copy or worktree. Give a replaced writer its own location. For review, bind each candidate with `--file PATH`. Give the reviewer the original criteria and artifacts without the author's verdict.
- After dispatch, save the host handle with `handle TASK GEN KEY ATTEMPT HOST-ID`. Record the observation with `result TASK GEN KEY ATTEMPT done|not-run|approved|changes --file EVIDENCE`. For review, pass `--reviewer CONTEXT-ID`; ask the reviewer to save a JSON verdict with the returned `attempt` and `inputs`, its `reviewer` context ID, `outcome` and findings. Only use `not-run` with proof of non-execution. For an unconfirmed external effect, query its handle or destination before retrying. Use `--replace` for local or review attempts. Only the current attempt can be accepted. A changed review candidate needs a new review attempt.
- `checks TASK GEN MANIFEST` summarizes a JSON observation with `run`, unique `planned` check IDs, and a `results` object mapping final IDs to PASS, FAIL, SKIP or NOT_RUN. Omitted IDs remain missing. An optional `supplements` names an earlier run. Record `inputs` as file paths mapped to their SHA-256 digests when tested. `finish --passing-run ID` requires a complete passing original run bound to the delivered files.
- `status` lists unfinished work. `status TASK` returns the handoff. A replacement Lead uses `resume TASK EXPECTED-GENERATION` once, checks the latest user direction, reconciles pending work against primary evidence, and continues. A losing or stale Lead stops. Returning workers cannot publish to shared targets. The Lead verifies the accepted candidate and handles any authorized shared update. Protect a live shared target against concurrent edits using the host's conditional operation.
- For unattended work, use the host's authorized restart facility if available before the first external effect and remove the registration on completion. Without one, leave a handoff for the next invocation. The journal does not start sessions by itself.

The same workflow applies in Codex, Claude Code, Antigravity and Pi. Use the selected host's actual dispatch, status and permission facilities. With no native subagent, use a permitted fresh session of the same account for required independent review. Keep unavailable, failed and successfully completed attempts distinct.
