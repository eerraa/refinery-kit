# Adaptive path (`refinery`)

Read this when the trusted config has a `policy`. Without one, every change takes the reviewed path in SKILL.md. For light-lane changes this file overrides what SKILL.md, review.md and escalation.md say about the gate at `submit` and `land`, about what a verdict gives, about READY and about `stop`. It adds `cover` and `release`.

## 1. Routing

`submit` routes each change from its diff since start's base and prints `lane=light` or `lane=strict`. Land and promotion compute the lane again from the diff.

A change is strict when the diff touches `.refinery/`, a `gate_definition_globs` path or a `policy.strict_paths` glob, when its changed lines exceed `policy.light_max_lines` (unless every changed path matches a `policy.light_paths` glob), or when `policy.default_lane` is `strict`. `submit C --sha SHA --strict` raises a change to strict for all its rounds. Nothing lowers a lane. A strict change follows SKILL.md unchanged.

## 2. Light lane

1. `submit` runs the slot, scope and tests checks and `checks.fast_cmd`, never the gate. The light lane needs `checks.fast_cmd`.
2. `land C...` puts SUBMITTED light changes on the integration branch before review (LANDED). It refuses other targets, a protected integration branch, and more than `policy.max_unreviewed` (default 8) unreviewed changes. Landing light changes alone runs no gate. A land that includes a READY change gates the candidate. A refused land leaves them SUBMITTED.
3. `cover --model M [C...]` records one review per LANDED change (CHECKING). It prints a batch brief, then one line per change with its task, brief and verdict file. Dispatch one fresh read-only reviewer with the batch brief and record its handle for each task. Without names it takes every LANDED change the model may review and reports the others as skipped. [Reviewer independence](review.md#4-independence) is unchanged.
4. Run `verdict C --file F` for each change. Approval gives PROMOTED. Any other verdict gives FLAGGED. A LANDED or flagged change stays on the branch: `stop` and `fix` refuse it. If no reviewer can cover it or its contract is wrong, ask the owner. Plan a repair change, start it from the integration branch and link it with `flow.py rule "repairs C: <what it repairs>" --change <repair>`, before or after the repair lands or is promoted. The repair takes its own lane and review. Once the repair is PROMOTED, the flagged change is settled. If the repair is flagged too, ask the owner.
5. `review C --model M` before landing stays allowed. The change then keeps the reviewed path, with its fix round and stop. After landing, `review` acts as `cover` for that one change.

## 3. Release

`release [--dry-run]` checks the integration head before the branch leaves by the project's own route, such as a pull request. `--dry-run` runs the same checks and the gate without recording the release. It refuses while a change that landed before review has neither an approved review nor, after a rejection, a reviewed and PROMOTED repair on the branch. It refuses commits made on the branch after the last recorded promotion and a pending promotion journal. It then requires a passing gate receipt for the head's tree made from the release base (the last release, else the head before the first recorded promotion, else the root commit) and runs the gate from that base when none matches. Run it before every hand-off of the branch.

## 4. Lead builds

With a policy whose `default_lane` is `light`, `start --self` leaves the run free for other changes. Self-build only small light changes and keep no detail of them afterwards. A reviewer of the Lead's family cannot cover them in a cross-family run without [`--fallback`](outage.md#4-no-other-family-can-run). Leave rulings on your own change to the owner.

## 5. Pace

`next` shows each change's lane and lists the unreviewed or flagged changes on the branch. `report` shows minutes to the integration branch per lane against `policy.targets_minutes`. Cover when several changes wait or the cap is near.
