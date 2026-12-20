# Delegate skill

`skills/delegate/` is a portable, orchestrator-neutral skill for bounded implementation work. The orchestrator plans and reviews; an implementer engine (`opencode`, `codex`, `claude` or `agy`) explores, edits within a strict file scope, runs its check, fixes failures and leaves changes in the unit's worktree.

Skill entry points:

- [SKILL.md](../../skills/delegate/SKILL.md): workflow and decision rules.
- [references/engines.md](../../skills/delegate/references/engines.md): engines, tiers, routing and scopes.
- [references/running.md](../../skills/delegate/references/running.md): CLI flags, execution loop, jobs, batches and commit trailers.
- [README.md](../../skills/delegate/README.md): install and repository contracts.

The skill stays outside `templates/base/` and is not copied into consumer repositories or `.standard.lock`. Repositories interact with it through `.standard.toml`, `.agent-scopes.toml`, `.agent-delegate/`, hooks and commit trailers; see [agents.md](../agents.md) and [workflow.md](../workflow.md).

## Orchestration flow

```mermaid
flowchart TD
    A["Read repo rules; optional --explore summary"] --> B["start.sh: issue worktree and branch"]
    B --> C["Write handoff, write/read scope and --check"]
    C --> D["delegate.py tier --prompt-file ... --cwd worktree"]
    D --> E{"Status passed or unchecked?"}
    E -->|No| F["Needs orchestrator: inspect status and adjust"]
    F --> C
    E -->|Yes| G["Inspect diff; optional --commit on unit branch"]
    G --> H["pr.sh draft PR and review_tier.py"]
    H --> I["CI check and formal reviewer agent"]
    I --> J["finish.sh queues auto-merge and cleans up"]
```

On a non-OK status, fix small issues directly, sharpen the handoff, adjust the scope or escalate one tier (`--next <tier>` or `on_fail = "next-tier"`). See the status table below for the reason and exit code.

A long unit or batch uses `--submit`, then `--wait <job>` in a background shell. Multi-unit plans use `--unit` contracts or `--batch <dir> --parallel N`; units run in `depends_on` order and never share a worktree or overlapping write paths.

## Execution loop

```mermaid
flowchart TD
    A["Resolve engine, model, routing and scope; snapshot worktree"] --> B["Run engine round in sandbox"]
    B --> C{"Guard: changed path outside write scope?"}
    C -->|Yes| D["scope_breach: exit 4"]
    C -->|No| E{"Check passes or no --check?"}
    E -->|No, attempts left| F["Feed filtered failure to same session"]
    F --> B
    E -->|Yes| G{"Review blocks change?"}
    G -->|Yes, review rounds left| H["Send blocking findings to implementer session"]
    H --> B
    G -->|No| I["Save ledger and artifacts"]
    I --> J["Optional --commit"]
```

Other exit codes: `2` for invalid flags, config, nested delegation (`DELEGATE_DEPTH >= 1` without `--allow-nested`) or a dangerous `--cwd` (`/` or `$HOME`, refused even with `--dry-run`); `3` when the engine binary or `bwrap` is missing. `scope_breach` wins over other statuses because the guard runs after every round before the check or review step. Check failures feed filtered output to the same session up to `--max-attempts` (default `3`) and stop early as `no_progress` on a duplicate failure signature; attempts exhausted end as `check_failed`, both exit `5`. A timeout resumes once when the engine reported a session id, then exits `124`; a transient failure retries with backoff and falls back to the next routed model only when a routing profile provides one, otherwise it ends as `engine_error` with the engine exit code. `--review auto` reviews `hard` units in a fresh read-only session; `always` and `never` override it, and blocking findings get up to two review rounds before `review_failed` (exit `7`). `--commit` runs only on `passed` or `unchecked` status with changes; a protected branch or rejecting hook gives exit `6`.

## Sandbox

Before the first round, `scope.py` turns `--scope` or `--write`/`--read` into a plan:

- **Write paths:** write paths plus existing toolchain outputs next to tracked manifests (`build.gradle*`, `package.json`, `Cargo.toml`, `pyproject.toml`, `setup.py`). Claude also gets `deny_write` for tracked paths outside that set.
- **Readable paths:** write paths, `--read` paths, toolchain outputs, `scripts/` and top-level files. Tracked paths outside that set are masked or denied from reads unless `--no-read-block` is passed.
- **Guard:** the worktree is snapshotted before the run. After every round, changed paths (including untracked files and renames) outside `write` fail the run with `scope_breach` and exit `4`. `.agent-delegate/` is excluded from the guard. On `scope_breach`, the summary prints a read-only adjustment suggestion: `--write` flags and, for a named `--scope`, a `[scope.<name>]` TOML snippet combining existing and breached write paths. Inspect the diff before widening the scope; `.agent-scopes.toml` is never modified automatically.
- **Git:** the worktree `.git` entry and the shared common git directory are read-only during execution. Commits happen only through `--commit` after the run.

Validate `.agent-scopes.toml` before delegating with `python3 skills/delegate/scripts/scope.py --validate --cwd <repo>` or `python3 skills/delegate/scripts/delegate.py --validate-scopes --cwd <repo>`. Both are no-ops when the file is absent, exit `0` when valid, and print errors to stderr with exit `2` when invalid. Validation catches bad TOML, unknown keys, wrong types, empty scopes, absolute or `..` paths, protected paths (`.git`, `.agent-delegate`), missing paths, duplicates, and `read` paths covered by `write`. `scripts/check/standard.py` runs the same checks in CI, so invalid `.agent-scopes.toml` fails the standard check with exit `1`.

### Per-engine sandbox

| Engine | Invocation | Filesystem and home | Network and git |
| --- | --- | --- | --- |
| `opencode` (default) | `opencode run --standalone --auto --format json --archived` wrapped in `bwrap` | Read-only `/`; only write paths and toolchain outputs bound writable; `$HOME` replaced by `--tmpfs` with only OpenCode directories writable and minimal read-only binds for the binary and its shebang interpreter; `/tmp` masked unless the worktree lives under `/tmp`; denied reads become a `--tmpfs` directory or an empty regular `0o444` mask file (never `/dev/null`); `$XDG_RUNTIME_DIR` masked by `--tmpfs` when it does not cover `/run/systemd`, is not `/`, and does not overlap `--cwd`; existing `/var/run/docker.sock` and `/run/docker.sock` masked with the same regular file (deduplicated by realpath); `.git` paths re-bound read-only after writable binds | Network stays open for model API and `gh`. Scoped runs set `OPENCODE_DISABLE_PROJECT_CONFIG=1` and `OPENCODE_CONFIG_CONTENT='{"mcp":{}}'` to ignore project config and host MCP servers. `bwrap` missing exits `3` unless `--no-sandbox` is passed; `--no-sandbox` skips bubblewrap and leaves only the post-run guard. |
| `codex` | `codex exec -C <cwd> --json` with `approval_policy="never"` | Scoped runs use `default_permissions="delegate"` and `permissions.delegate.filesystem`: `:root` read, `:tmpdir`/`:slash_tmp` write, write paths and outputs `write`, denied reads `deny`. Unscoped runs use `-s workspace-write`, or `-s read-only` for review. | Scoped runs set `permissions.delegate.network.enabled=false` and cannot isolate MCP servers: Codex CLI merges `-c` overrides into the `~/.codex/config.toml` tables, so `-c mcp_servers={}` does not clear inherited host MCP servers. |
| `claude` | `claude -p --output-format stream-json` with `--settings` and `--strict-mcp-config` | Sandbox is enabled with `failIfUnavailable: true`, `autoAllowBashIfSandboxed: true` and `allowUnsandboxedCommands: false`. Scoped runs allow `Edit` only on write paths and outputs, deny `Read` on blocked paths, and deny writes to `.git` and paths outside the scope. Read-only runs use `--permission-mode plan`; scoped writes use `dontAsk`. | Network is a strict allowlist, empty by default unless `--allow-domain <host>` is repeated. `WebFetch`, `WebSearch`, `Bash(git commit *)` and `Bash(git push *)` are denied. |
| `agy` | `agy --output-format json --mode accept-edits --no-server --settings <session JSON> -p <prompt>` wrapped in `bwrap`; fix rounds resume with `--conversation <id>` | Same `bwrap` prefix as OpenCode, but under the masked `$HOME` only `~/.gemini/antigravity-cli` is rebuilt (a tmpfs where only `conversations/` and `brain/` are bound writable, code-bearing subdirectories are read-only and the top-level files are copied in) besides the read-only binary. The session `--settings` (never saved) allow `write_file` only on write paths and outputs, deny writes to `.git` and reads of blocked paths, and set `trustedWorkspaces = []`. `trustedWorkspaces = []` does not keep workspace MCP servers and hooks off: agy 1.6.1 print mode still starts the servers of, and runs the hooks in, `.agents/mcp_config.json` and `.agents/hooks.json` of the cwd and of every ancestor directory (checked live with a subdirectory cwd). Sandboxed runs therefore bind an empty read-only file (`{"mcpServers": {}}` or `{}`) over each of those files that exists, from the cwd up to `/`. `--no-sandbox` masks nothing: agy then starts the workspace MCP servers and runs the workspace hooks of the cwd and of every ancestor directory on the host, outside any sandbox. The repository's `run_check` server stays offered, `mcp(*)` denies the call and the call fails the round. agy auto-approves workspace edits in `accept-edits` mode, so `bwrap` and the guard hold the scope. agy's own `--sandbox` has no effect nested in `bwrap` (tested with agy 1.6.1) and is not passed. | Network stays open for the model API. `mcp(*)`, `read_url(*)`, `execute_url(*)`, `download_url(*)`, `command(git commit)` and `command(git push)` are denied; allowed commands are the check and the read-only set below. `--no-server` keeps a shared agy server, which runs outside the sandbox, from running the turn. Sandboxed runs set `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`: the keyring is on the masked D-Bus session bus, so sign in once with `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 agy login`. Running host agy without `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` can drop the file token; set it in your shell profile. File-token login stores the OAuth token as a plain file, `~/.gemini/antigravity-cli/antigravity-oauth-token-unified` (agy 1.6.1; another top-level file holding `refresh_token` is found by content, and `DELEGATE_AGY_TOKEN_FILE` may name one, only inside that directory). Inside `bwrap` the state dir is a `tmpfs` rebuilt from an allowlist. Only `conversations/` and `brain/` are bound writable: they are host-persistent state (files written there survive the run), so conversations persist and fix rounds resume. `log/`, `crashes/` and `media_cas/` get an empty `tmpfs`; `cache/`, `implicit/` and `presence/` (agy rewrites its default project ID there) are copied in and their writes discarded; every other subdirectory, `bin/`, `builtin/`, `plugin_data/`, `updater/` and any unknown future one, is bound read-only, because host agy loads hooks and binaries from them outside any sandbox. Relative symlinks are recreated. Top-level files (the token, `settings.json`, the WAL-mode `conversation_summaries.db`) are copied in as regular `0600` files from a private `0700` stage in `$XDG_RUNTIME_DIR` (else the temp dir), mounted read-only, so a sandbox WAL never shares a host database. The host token is never mounted, so agy's refresh (write a temp file, then rename it over the token) stays inside the tmpfs and succeeds; the refreshed copy and the stage are discarded after the run (Google refresh tokens do not rotate, so the host file stays valid). agy's file tools are denied `read_file` on every staged file and every token file found. Suspect entries are those in `conversations/` and `brain/` that host agy could load: symlinks, devices, FIFOs, sockets, files with any exec bit, and files named like agy config (`hooks.json`, `plugin.json`, `plugins.json`, `mcp_config.json`, `mcp.json`, `.mcp.json`, `settings.json`, `sidecar.json`, `sidecars.json`, `skills.json`, `rules.json`, `agents.json`) or `*.so`. Before staging, delegate records every suspect entry with its inode, mode, size, mtime and ctime (the baseline) in a run journal under `~/.local/state/delegate-agy/runs/` (written and locked under a temporary name, then renamed to `run-*.json`), which it holds locked (`flock`) for the whole run; that directory sits under the masked `$HOME`, so the sandbox can neither forge nor clear it. Entries in the baseline, unchanged at the same path, are host agy's own (its executable `brain/<id>/scratch/*.sh`, say) and never block a run; ctime cannot be set from user space, so a sandbox that rewrites one in place, or moves it with its directory, no longer matches. After each round, before the ledger entry and any commit, delegate moves every suspect entry not in the baseline to a fresh `0700` quarantine dir, `~/.local/state/delegate-agy/quarantine/<time>-<pid>-<n>/` (every level `0700`; same relative path; across filesystems a regular file or symlink is copied, mode kept and links not followed, then deleted; an entry that can be neither moved nor copied, such as a FIFO, is deleted), records the status `persisted`, makes no commit, names the entries and the quarantine dir, and exits `4`. A backstop scan in a `finally` covers every path (`--no-ledger`, a cwd outside a repository, errors, and `SIGTERM`, which a sandboxed agy run turns into an exit). The first `SIGTERM` or `SIGINT` ends the run through that `finally`; from the start of the cleanup, further ones are held, so the engine kill, the scan, the stage removal and the handler restore all run; a signal held on a normal exit is raised again once the previous handlers are back. The journal is removed only after the final scan and its quarantine returned; a run whose scan was cut, or one killed outright (`SIGKILL`, power loss), leaves its journal unlocked, and the next sandboxed run quarantines every suspect entry not in that journal's baseline, warns, and removes the journal only once that quarantine finished. Recovery reads only regular `run-*.json` files and skips anything else in `runs/` with a warning. Residual risk: delegate cannot tell a suspect entry that a concurrent interactive host agy session creates during a delegated run (or after a killed one) from a plant, so it quarantines it too and the delegated run exits `4`; the file is moved, never deleted, and the user can move it back. Residual risk: a run can still rewrite the data of any conversation in `conversations/` and `brain/` (another conversation's SQLite db, transcripts, artifacts, `plan.json`, undelivered messages). Host agy reads these into model context when that conversation runs again, so this is a prompt-injection path into a later unsandboxed session that the scan cannot tell from agy's own writes. Regular data files of any other name (scratch files, messages, screenshots) are agy's own and stay. Token values, and any Google OAuth token shape (`ya29.` or `1//0` followed by at least 20 token characters, so a token agy refreshed inside the sandbox too), are redacted from the result, the ledger and artifacts. Without a token a sandboxed run exits `3` with the login hint. Residual risk: the allowed read-only commands (`cat`, `grep`, …) can still read the copy inside the sandbox, and the sandbox has network. Besides the check, the session allows only read-only commands with no exec, pager or output-file option: `git status`, `git diff`, `git log`, `git show`, `git ls-files`, `ls`, `cat`, `head`, `tail`, `wc`, `grep` (search with `grep -r` or agy's own file tools). `git grep` (`-O<cmd>`), `find` (`-exec`) and `rg` (`--pre`) are not allowed: they run programs, and agy skips its own safety review when an allow rule decides. The agy environment sets `GIT_PAGER=cat`, `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null` and unsets `GIT_EXTERNAL_DIFF`, and deny rules match `--output`, `--ext` and `--textc` anywhere after `git` in a command, whatever quotes or blanks precede them (`git --output`, `--ext-diff`, `--textconv`); other tools' options such as `eslint --ext` stay allowed, and a check a deny rule matches gets no allow rule. A check that contains `(`, `)`, `*`, a newline, or starts with `regex:` gets no `command(...)` rule, because it could end or widen agy's `action(target)` rule; agy cannot run such a check, and delegate still runs it after each round. With a host routing profile active, `--engine agy` alone exits `2` (`profile go runs tier easy on opencode, not agy`): pass `--plan agy`. `--no-sandbox` skips `bwrap` and uses the keyring. |

`--no-sandbox` applies to the OpenCode and agy `bwrap` wrappers. Codex and Claude rely on their own native permission profiles. Claude always passes `--strict-mcp-config`, so host and project MCP servers stay out unless `run_check` is configured. Scoped OpenCode runs set `OPENCODE_DISABLE_PROJECT_CONFIG=1` and `OPENCODE_CONFIG_CONTENT='{"mcp":{}}'`, ignoring project config and host MCP servers by default. Scoped Codex runs cannot clear inherited MCP servers: Codex CLI merges `-c` overrides into the `~/.codex/config.toml` tables, so `-c mcp_servers={}` does not replace host `mcp_servers` entries. `--cwd /` and `--cwd "$HOME"` are refused with exit `2`, even with `--dry-run`.

### Check execution

`--check` runs after each engine round in the worktree outside the engine sandbox. Codex and Claude also receive a one-tool `run_check` MCP server that runs the same command on demand; its output keeps the last 200 lines and times out after 1800 seconds. The check is controlled by the orchestrator, not proposed by the engine.

### GitHub token

Engine subprocesses do not receive host GitHub tokens by default: `delegate.py` strips `GH_TOKEN`, `GITHUB_TOKEN` and `DELEGATE_GH_TOKEN`. Pass `--allow-gh` (or `allow_gh = true` in a unit contract) to opt in. The token is resolved from `DELEGATE_GH_TOKEN`, then `GH_TOKEN`, then `GITHUB_TOKEN`, then `gh auth token`, and injected only as `GH_TOKEN`. With `--allow-gh`, Claude runs add `api.github.com` to their allowed network domains. Scoped Codex runs disable network, so `--allow-gh` emits a warning and injects no token. Sandboxed runs strip host session sockets (`SSH_AUTH_SOCK`, `DBUS_SESSION_BUS_ADDRESS`), and a warning lists inherited unrelated secret variable names (never values). Token values are replaced with `***` in saved artifacts and printed reports. Prefer a fine-grained read-only token to limit blast radius.

### Isolation summary

```mermaid
flowchart LR
    O["Orchestrator host"] -->|"scope plan + prompt"| D["delegate.py"]
    D -->|"opencode"| B["bwrap: ro /, tmpfs HOME, writable write paths, ro .git"]
    D -->|"codex"| C["permissions.delegate filesystem + no network"]
    D -->|"claude"| L["--settings sandbox + deny rules + domain allowlist"]
    D -->|"agy"| Y["bwrap: tmpfs HOME + agy state dir; session --settings rules"]
    B --> W["Unit worktree"]
    C --> W
    L --> W
    Y --> W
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
| `persisted` | `4` | agy left symlinks, executables or config in its persistent state; delegate moved them to `~/.local/state/delegate-agy/quarantine/` and made no commit. Entries that were there before the run never block it. |
| `check_failed` | `5` | Attempts exhausted with a failing check. |
| `no_progress` | `5` | A failing check repeated the same failure signature. |
| `review_failed` | `7` | Independent review still found blocking findings after retry rounds. |
| `not committed` | `6` | `--commit` refused a protected branch or a git hook failed. |
| `timeout` | `124` | Engine exceeded `--timeout` after its one wrap-up resume. |
| `engine_error` | engine code | Engine failed with a non-transient error. agy also ends here, with exit `1`, when it soft-denies a tool (exit `0`) or reports a status other than `SUCCESS`. |

Protected branches for `--commit` are `main`, `master`, `dev`, `develop`, `milestone/*`, plus `integration_branch` and `release_branch` from `.standard.toml`. The commit includes the changed files, `.agent-delegate/ledger.jsonl`, `.agent-delegate/.gitignore` and the saved handoff; trailers include `Co-Authored-By` when configured and `AI-*` metadata from the run.

## Artifacts

`.agent-delegate/ledger.jsonl` records each run, its model, scope, tokens, timing, guard, check and review verdicts. `.agent-delegate/handoffs/<sha256>.md` keeps the handoff for `--replay` and comparison. `.agent-delegate/runs/<id>/` is gitignored and holds `diff.patch`, `events.jsonl`, `report.md`, `check.log`, `stderr.log` and review reports. Inspect runs with `python3 skills/delegate/scripts/ledger.py list|stats|show <id>|compare <ref>` and `history.py stats`.
