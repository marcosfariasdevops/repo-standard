# Engines, tiers and scope

How a run reaches an engine, how tiers map to models, and how each unit is held to its files. See [SKILL.md](../SKILL.md) for the workflow.

## Engines

| Engine | Invocation | Sandbox | Models & notes |
| --- | --- | --- | --- |
| `opencode` (default) | `opencode run --standalone --auto --format json` | `bwrap` (read-only `/`, `$HOME` masked via `--tmpfs` exposing only OpenCode dirs/binary and the worktree, writable `--write` + build outputs, `.git` read-only, masked reads; network stays open for API access) | Uses free models by default (`--show-models`); non-free or metered models require a flat routing profile or `--allow-paid`. |
| `codex` | `codex exec --json` | `permissions.delegate.filesystem` + `permissions.delegate.network.enabled=false` profile (or `workspace-write` / `read-only`) | Takes `model` and `effort` (`low`, `medium`, `high`, `xhigh`, `max`). Supports `run_check` MCP tool and `--output-schema`. |
| `claude` | `claude -p --output-format stream-json` | `--settings` sandbox (`failIfUnavailable: true`, `allowUnsandboxedCommands: false`, `Edit`/`Read` rules, `WebFetch`/`WebSearch`/`git commit`/`git push` denied) | Takes `model` and `effort`. Supports `run_check` MCP tool, `--allow-domain`, `--permission-mode`, and `--max-budget-usd`. |

## Built-in tier defaults

Used when `~/.config/delegate/routing.toml` is absent or `--tiers` is passed:

| Tier | `opencode` | `codex` | `claude` |
| --- | --- | --- | --- |
| `easy` | `opencode/hy4-flash-free` | `gpt-6.2-sol`, `low` | `claude-sonnet-5-5`, `low` |
| `medium` | `opencode/deepseek-v4.1-flash-free` | `gpt-6.2-sol`, `medium` | `claude-opus-5-5`, `medium` |
| `hard` | `opencode/deepseek-v4.1-flash-free` | `gpt-6.2-sol`, `high` | `claude-opus-5-5`, `xhigh` |

Override defaults in `~/.config/delegate/tiers.json` (`$DELEGATE_TIERS` or `--tiers`) or use a routing profile in `~/.config/delegate/routing.toml` (`$DELEGATE_ROUTING` or `--plan`), copied from [templates/routing.toml](../templates/routing.toml).

- Each provider specifies `engine` (`opencode`, `codex`, `claude`) and `billing` (`free`, `flat`, `metered`), and optional `co_author = "Name <email>"`.
- Each tier in a profile maps to an ordered list of models on a single engine: the first runs, and the rest act as fallbacks on rate/usage limits or transient errors.

## Scope and `.agent-scopes.toml`

Give every writing unit a scope via `--write <path>` / `--read <path>` or `--scope <name>` from `.agent-scopes.toml` at the repository root:

```toml
[scope.android]
write = ["androidApp"]
read = ["sharedLogic", "sharedUI"]
check = "./gradlew :androidApp:compileDebugKotlin --offline -q"
```

- Only `write` paths (and existing toolchain outputs next to `Cargo.toml`, `package.json`, `pyproject.toml`, `build.gradle*`) stay writable.
- Tracked paths outside `write` and `read` are hidden/denied from reads unless `--no-read-block` is passed; top-level files and `scripts/` stay readable.
- Engines inherit a host GitHub token (`GH_TOKEN` from the environment or `gh auth token`) so `gh` can reach GitHub where the engine's network allows it (OpenCode by default; Codex disables network; Claude needs `--allow-domain` for GitHub hosts). Set `GH_TOKEN` to a fine-grained read-only token to limit blast radius; token values are redacted from saved run artifacts and printed reports.
- After every round, `scope.guard()` verifies the diff; any modification outside `write` fails the run with exit code `4`.
- `.git` (both the worktree `.git` entry and shared common git directory) is always read-only during execution.
