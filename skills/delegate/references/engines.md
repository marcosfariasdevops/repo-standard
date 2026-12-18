# Engines, tiers and scope

How a run reaches an engine, how tiers map to models, and how each unit is held to its files. See [SKILL.md](../SKILL.md) for the workflow.

## Engines

| Engine | Invocation | Sandbox | Models & notes |
| --- | --- | --- | --- |
| `opencode` (default) | `opencode run --standalone --auto --format json` | `bwrap` (read-only `/`, `$HOME` masked via `--tmpfs` exposing only OpenCode dirs/binary and the worktree, writable `--write` + build outputs, `.git` read-only, masked reads; denied files and Docker sockets overlaid with an empty regular `0o444` mask file instead of `/dev/null`; `$XDG_RUNTIME_DIR` masked via `--tmpfs` when safe) | Uses free models by default (`--show-models`); non-free or metered models require a flat routing profile or `--allow-paid`. Accepts optional `effort` (`low`, `medium`, `high`, `xhigh`, `max`), passed as `-m <model>#<effort>`. Scoped runs set `OPENCODE_DISABLE_PROJECT_CONFIG=1` and `OPENCODE_CONFIG_CONTENT='{"mcp":{}}'` to ignore project config and host MCP servers. |
| `codex` | `codex exec --json` | `permissions.delegate.filesystem` + `permissions.delegate.network.enabled=false` profile (or `workspace-write` / `read-only`) | Takes `model` and `effort` (`low`, `medium`, `high`, `xhigh`, `max`). Supports `run_check` MCP tool and `--output-schema`. Scoped runs cannot clear inherited MCP servers: Codex CLI merges `-c` overrides into `~/.codex/config.toml` tables, so `-c mcp_servers={}` does not remove host `mcp_servers`. |
| `claude` | `claude -p --output-format stream-json` | `--settings` sandbox (`failIfUnavailable: true`, `allowUnsandboxedCommands: false`, `Edit`/`Read` rules, `WebFetch`/`WebSearch`/`git commit`/`git push` denied) | Takes `model` and `effort`. Supports `run_check` MCP tool, `--allow-domain`, `--permission-mode`, and `--max-budget-usd`. Always passes `--strict-mcp-config` so host/project MCP servers stay out. |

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
- Validate the file statically with `python3 skills/delegate/scripts/scope.py --validate --cwd <repo>` or `python3 skills/delegate/scripts/delegate.py --validate-scopes --cwd <repo>`; both exit `2` on errors and are no-ops when the file is absent. The checks cover TOML syntax, top-level and per-scope keys (`write`, `read`, `check`), types, non-empty `write`/`read`, repository-relative paths without `..`, protected `.git`/`.agent-delegate` paths, missing paths, duplicate entries, and `read` paths already covered by `write`. `scripts/check/standard.py` enforces this in CI and exits `1` on invalid scopes.
- Engine subprocesses do not inherit host GitHub tokens by default: `GH_TOKEN`, `GITHUB_TOKEN` and `DELEGATE_GH_TOKEN` are stripped. Pass `--allow-gh` (or `allow_gh = true` in a unit contract) to opt in. The token resolves in order `DELEGATE_GH_TOKEN`, `GH_TOKEN`, `GITHUB_TOKEN`, then `gh auth token`, and is injected only as `GH_TOKEN`. Claude gets `api.github.com` added to its allowed domains automatically; scoped Codex runs disable network, so `--allow-gh` warns and injects nothing. Host session sockets (`SSH_AUTH_SOCK`, `DBUS_SESSION_BUS_ADDRESS`) are stripped from sandboxed runs, and inherited unrelated secret variables trigger a warning with names only. Token values are redacted from saved run artifacts and printed reports. Prefer a fine-grained read-only token to limit blast radius.
- After every round, `scope.guard()` verifies the diff; any modification outside `write` fails the run with exit code `4`.
- `.git` (both the worktree `.git` entry and shared common git directory) is always read-only during execution.
- `bwrap` masks denied files and Docker sockets with an empty regular `0o444` file instead of `/dev/null`; `$XDG_RUNTIME_DIR` is masked via `--tmpfs` unless it covers `/run/systemd`, is `/`, or overlaps `--cwd`.
- `--cwd /` and `--cwd "$HOME"` are refused with exit `2`, even with `--dry-run`.
