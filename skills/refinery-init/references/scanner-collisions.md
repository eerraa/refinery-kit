# Worktree Scanner Collisions & Extra-Directory Configuration

Nesting manual Git worktrees inside `.refinery/worktrees/` inherits workspace trust in agent harnesses, but some build/test tools scan hidden subdirectories or resolve parent dependencies upward.

## 1. Upward `node_modules` Resolution (JS/TS Repositories)
Node.js and TypeScript resolve `node_modules/` and `@types/` by walking **upward** to ancestor directories. If `<primary>/node_modules` exists and worktrees sit at `<primary>/.refinery/worktrees/w1`, tests or `tsc` running inside `w1` (or a nested gate worktree) silently inherit `<primary>/node_modules` even when a ticket changes `package.json` or lockfiles — causing **false-green gates**.

- **Recommended fix**: Place `worktrees_dir` at a sibling directory outside `<primary>` (e.g., `../<repo>-refinery-worktrees`), and configure your harness's extra-directory permission below.
- `slots.py gate` creates temporary detached gate worktrees inside the resolved `worktrees_dir`, so choosing a sibling directory isolates **both** worker slots and gates from `<primary>/node_modules`.

## 2. Tool-Specific Scanner Exclusions (When Using Nested `.refinery/worktrees`)

| Tool | Risk | Exclusion Config (`team` mode) |
| :--- | :--- | :--- |
| **Jest** | Default `testPathIgnorePatterns` ignores `/node_modules/` only — scans `.refinery/worktrees/`. | `"testPathIgnorePatterns": ["/node_modules/", "/\\.refinery/"]` |
| **Vitest** | Custom `exclude` lists can omit `.refinery`. | `exclude: [...configDefaults.exclude, '**/.refinery/**']` |
| **TypeScript (`tsc`)** | Explicit globs or custom `include` can match `.refinery/worktrees/`. | `"exclude": ["node_modules", ".refinery"]` in `tsconfig.json` |
| **Flat ESLint (`eslint.config.*`)** | Global ignores must explicitly include `.refinery/**` if custom rules scan broadly. | `{ ignores: [".refinery/**"] }` |
| **Pytest** | Custom `norecursedirs` overriding pytest's default `.*` skip will scan `.refinery/`. | Keep `.*` or add `.refinery` to `norecursedirs` |
| **Docker** | `docker build .` sends `.refinery/` into the build context unless ignored. | Add `.refinery` to `.dockerignore` |

In **`private` mode**, you cannot edit tracked project configs (`jest.config.*`, `tsconfig.json`, `.dockerignore`), so any proven collision requires using a sibling `worktrees_dir`.

## 3. Harness Extra-Directory Settings (When Using Sibling Worktrees)
When `worktrees_dir` is a sibling directory (e.g., `../<repo>-refinery-worktrees`):
- **T3 Code**: Pass the exact absolute path of the sibling worktree in the `delegate_task` prompt (`isolation: "shared"`).
- **Paseo**: Register the sibling worktree directory as a workspace (or configure workspace `cwd` access) and pass its `workspaceId` to `create_agent`.
- **Claude Code**: Launch with `--add-dir ../<repo>-refinery-worktrees` (or add it to `permissions.additionalDirectories` in `.claude/settings.local.json`).
- **Codex CLI**: Launch with `--add-dir ../<repo>-refinery-worktrees` and verify `.git` write access during preflight (create and remove a temporary file in `git rev-parse --git-dir`).
- **Antigravity**: Include the sibling directory in active workspace roots or verify filesystem access before dispatching `invoke_subagent`.
