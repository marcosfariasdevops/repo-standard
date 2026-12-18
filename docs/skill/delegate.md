# Delegate skill

`skills/delegate/` is a portable, orchestrator-neutral skill for bounded implementation work. The orchestrator plans and reviews; an implementer engine (`opencode`, `codex` or `claude`) explores, edits within a strict file scope, runs its check, fixes failures and leaves changes in the unit's worktree.

Skill entry points:

- [SKILL.md](../../skills/delegate/SKILL.md): workflow and decision rules.
- [references/engines.md](../../skills/delegate/references/engines.md): engines, tiers, routing and scopes.
- [references/running.md](../../skills/delegate/references/running.md): CLI flags, execution loop, jobs, batches and commit trailers.
- [README.md](../../skills/delegate/README.md): install and repository contracts.

The skill stays outside `templates/base/` and is not copied into consumer repositories or `.standard.lock`. Repositories interact with it through `.standard.toml`, `.agent-scopes.toml`, `.agent-delegate/`, hooks and commit trailers; see [agents.md](../agents.md) and [workflow.md](../workflow.md).

## Orchestration flow

```mermaid
flowchart TD
    A["Read AGENTS.md and CLAUDE.md"] --> B{"Need a short code summary first?"}
    B -->|Yes| C["delegate.py --explore: read-only JSON report"]
    B -->|No| D["start.sh: issue worktree on type/n-slug branch"]
    C --> D
    D --> E["Write handoff, write/read scope and --check"]
    E --> F["delegate.py tier --prompt-file ... --cwd worktree"]
    F --> G{"Outcome status"}
    G -->|passed or unchecked| H["Inspect changed files or ledger.py show --diff"]
    G -->|check_failed, no_progress, review_failed| I["Fix directly, sharpen handoff or escalate tier"]
    G -->|scope_breach| J["Adjust scope or split the unit"]
    G -->|engine_error or timeout| K["Inspect stderr, retry or switch profile/engine"]
    G -->|commit not made| L["Use a unit branch or fix the git hook failure"]
    I --> E
    J --> E
    K --> F
    L --> F
    H --> M["Optional --commit on the unit branch"]
    M --> N["pr.sh draft PR and review_tier.py"]
    N --> O["CI check and formal reviewer agent"]
    O --> P["finish.sh queues auto-merge and cleans up"]
```

A long unit or batch uses `--submit`, then `--wait <job>` in a background shell. Multi-unit plans use `--unit` contracts or `--batch <dir> --parallel N`; units run in `depends_on` order and never share a worktree or overlapping write paths.

## Execution loop

```mermaid
flowchart TD
    A["Resolve tier, model, routing and scope plan; snapshot worktree"] --> B{"DELEGATE_DEPTH >= 1 without --allow-nested?"}
    B -->|Yes| C["Refuse nested delegation: exit 2"]
    B -->|No| D["Build engine command and sandbox; run round"]
    D --> E{"Changed path outside write scope?"}
    E -->|Yes| F["scope_breach: exit 4"]
    E -->|No| G{"Engine result"}
    G -->|Timeout with session id, first time| H["Resume once with wrap-up prompt"]
    H --> D
    G -->|Timeout again| I["timeout: exit 124"]
    G -->|Transient error or rate limit| J["Retry with backoff or fall back to next routed model"]
    J --> D
    G -->|Other engine error| K["engine_error: engine exit code"]
    G -->|Success| L{"--check set?"}
    L -->|No| M["unchecked"]
    L -->|Yes| N{"Check passes?"}
    N -->|No, new failure and attempts left| O["Feed filtered failure to same session"]
    O --> D
    N -->|No, duplicate failure| P["no_progress: exit 5"]
    N -->|No, attempts exhausted| Q["check_failed: exit 5"]
    N -->|Yes| R["passed"]
    M --> S{"Independent review enabled and diff non-empty?"}
    R --> S
    S -->|No| T["Save ledger entry and run artifacts"]
    S -->|Yes, fresh read-only session| U{"Blocking findings?"}
    U -->|No| T
    U -->|Yes, fewer than 2 review rounds| V["Send blocking findings to implementer session"]
    V --> D
    U -->|Yes, no review rounds left| W["review_failed: exit 7"]
    T --> X{"--commit with OK status and changes?"}
    X -->|No| Y["Exit 0 or engine exit code"]
    X -->|Yes, protected branch| Z["commit not made: exit 6"]
    X -->|Yes, unit branch| AA["Commit changes, ledger and handoff; exit 0 or 6 on hook failure"]
```

Other exit codes: `2` for invalid flags, config or nested delegation; `3` when the engine binary or `bwrap` is missing. `scope_breach` wins over other statuses because the guard runs after every round before the check or review step. `--review auto` reviews `hard` units in a fresh read-only session; `always` and `never` override it. A timeout resumes once only when the engine reported a session id; a transient failure waits on backoff and uses a fallback model only when a routing profile provides one.

## Sandbox

Before the first round, `scope.py` turns `--scope` or `--write`/`--read` into a plan:

- **Write paths:** write paths plus existing toolchain outputs next to tracked manifests (`build.gradle*`, `package.json`, `Cargo.toml`, `pyproject.toml`, `setup.py`). Claude also gets `deny_write` for tracked paths outside that set.
- **Readable paths:** write paths, `--read` paths, toolchain outputs, `scripts/` and top-level files. Tracked paths outside that set are masked or denied from reads unless `--no-read-block` is passed.
- **Guard:** the worktree is snapshotted before the run. After every round, changed paths (including untracked files and renames) outside `write` fail the run with `scope_breach` and exit `4`. `.agent-delegate/` is excluded from the guard.
- **Git:** the worktree `.git` entry and the shared common git directory are read-only during execution. Commits happen only through `--commit` after the run.

### Per-engine sandbox

| Engine | Invocation | Filesystem and home | Network and git |
| --- | --- | --- | --- |
| `opencode` (default) | `opencode run --standalone --auto --format json --archived` wrapped in `bwrap` | Read-only `/`; only write paths and toolchain outputs bound writable; `$HOME` replaced by `--tmpfs` with only OpenCode directories writable and minimal read-only binds for the binary and its shebang interpreter; `/tmp` masked unless the worktree lives under `/tmp`; denied reads become a `--tmpfs` directory or `/dev/null` file; `.git` paths re-bound read-only after writable binds | Network stays open for model API and `gh`. `bwrap` missing exits `3` unless `--no-sandbox` is passed; `--no-sandbox` skips bubblewrap and leaves only the post-run guard. |
| `codex` | `codex exec -C <cwd> --json` with `approval_policy="never"` | Scoped runs use `default_permissions="delegate"` and `permissions.delegate.filesystem`: `:root` read, `:tmpdir`/`:slash_tmp` write, write paths and outputs `write`, denied reads `deny`. Unscoped runs use `-s workspace-write`, or `-s read-only` for review. | Scoped runs set `permissions.delegate.network.enabled=false`. |
| `claude` | `claude -p --output-format stream-json` with `--settings` and `--strict-mcp-config` | Sandbox is enabled with `failIfUnavailable: true`, `autoAllowBashIfSandboxed: true` and `allowUnsandboxedCommands: false`. Scoped runs allow `Edit` only on write paths and outputs, deny `Read` on blocked paths, and deny writes to `.git` and paths outside the scope. Read-only runs use `--permission-mode plan`; scoped writes use `dontAsk`. | Network is a strict allowlist, empty by default unless `--allow-domain <host>` is repeated. `WebFetch`, `WebSearch`, `Bash(git commit *)` and `Bash(git push *)` are denied. |

`--no-sandbox` applies to the OpenCode `bwrap` wrapper. Codex and Claude rely on their own native permission profiles.

### Check execution

`--check` runs after each engine round in the worktree outside the engine sandbox. Codex and Claude also receive a one-tool `run_check` MCP server that runs the same command on demand; its output keeps the last 200 lines and times out after 1800 seconds. The check is controlled by the orchestrator, not proposed by the engine.

### GitHub token

Engine subprocesses inherit `GH_TOKEN` (or `GITHUB_TOKEN`) from the host environment; if neither is set, `delegate.py` reads `gh auth token` and injects `GH_TOKEN`. OpenCode can reach GitHub with it, Codex disables network when scoped, and Claude needs `--allow-domain` for GitHub hosts. Token values are replaced with `***` in saved artifacts and printed reports. Prefer a fine-grained read-only token to limit blast radius.

### Isolation summary

```mermaid
flowchart LR
    O["Orchestrator host"] -->|"scope plan + prompt"| D["delegate.py"]
    D -->|"opencode"| B["bwrap: ro /, tmpfs HOME, writable write paths, ro .git"]
    D -->|"codex"| C["permissions.delegate filesystem + no network"]
    D -->|"claude"| L["--settings sandbox + deny rules + domain allowlist"]
    B --> W["Unit worktree"]
    C --> W
    L --> W
    W --> G{"scope.guard()"}
    G -->|"only write paths"| K["Check outside sandbox"]
    G -->|"outside write"| X["scope_breach: exit 4"]
    K --> R["Optional read-only review"]
    R --> M["Ledger, artifacts and optional --commit"]
```

## Statuses and exit codes

| Status | Exit | Meaning |
| --- | --- | --- |
| `passed` | `0` | Engine changed files, guard held, check passed and any review passed. |
| `unchecked` | `0` | No `--check` was given; guard and optional review still ran. |
| `scope_breach` | `4` | A round changed a path outside the write scope. |
| `check_failed` | `5` | Attempts exhausted with a failing check. |
| `no_progress` | `5` | A failing check repeated the same failure signature. |
| `review_failed` | `7` | Independent review still found blocking findings after retry rounds. |
| `not committed` | `6` | `--commit` refused a protected branch or a git hook failed. |
| `timeout` | `124` | Engine exceeded `--timeout` after its one wrap-up resume. |
| `engine_error` | engine code | Engine failed with a non-transient error or the sandbox refused to start. |

Protected branches for `--commit` are `main`, `master`, `dev`, `develop`, `milestone/*`, plus `integration_branch` and `release_branch` from `.standard.toml`. The commit includes the changed files, `.agent-delegate/ledger.jsonl`, `.agent-delegate/.gitignore` and the saved handoff; trailers include `Co-Authored-By` when configured and `AI-*` metadata from the run.

## Artifacts

`.agent-delegate/ledger.jsonl` records each run, its model, scope, tokens, timing, guard, check and review verdicts. `.agent-delegate/handoffs/<sha256>.md` keeps the handoff for `--replay` and comparison. `.agent-delegate/runs/<id>/` is gitignored and holds `diff.patch`, `events.jsonl`, `report.md`, `check.log`, `stderr.log` and review reports. Inspect runs with `python3 skills/delegate/scripts/ledger.py list|stats|show <id>|compare <ref>` and `history.py stats`.
