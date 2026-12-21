# ADR 0004: Opt-in ACP transport for delegate engines

## Status

Accepted.

## Context

delegate parses each engine's CLI output with its own parser, and permission handling is all or nothing: `opencode run --auto` approves every tool, and headless `agy -p` soft-denies whatever its session settings do not allow and still exits `0`. OpenCode 2.5.1 (`opencode acp`) and agy 1.6.1 (`agy acp`) ship an Agent Client Protocol v1 server; Codex 0.179.0 and Claude Code have none. Milestone 3 requires the most secure and most native option.

## Decision

Add an opt-in `transport = "acp"` per routing provider, accepted only for `opencode` and `agy`; `cli` stays the default until the ledger shows parity. `skills/delegate/scripts/acp.py` is a standard-library JSON-RPC 2.0 client that runs one server process per round inside the same `bwrap` prefix the CLI path builds (no second sandbox path). It advertises no `fs` and no `terminal` capability, sends `mcpServers: []`, and answers every `session/request_permission` from the unit scope, failing closed: only edits inside the write paths and the exact check command are allowed. Messages and rounds are bounded, and a timeout sends `session/cancel` and then kills the process group. `scope.guard()` stays the final authority on writes. External ACP adapters for Codex or Claude are out of scope.

## Consequences

- OpenCode over ACP no longer runs with `--auto`: edits and commands are decided per request, and each rejection lands in the ledger and the run report.
- One transcript format feeds the ledger for both engines; the CLI parsers stay for the default transport.
- `agy acp` has no `--settings` or `--json-schema`: the session settings (Default mode, `toolPermission: strict`, no allow rules, so every edit and command is asked; a session that leaves the selected mode fails the round) go from a `0600` file in the private stage into the sandbox's own `settings.json`, and agy reports over ACP are parsed from text, so a sandbox is required for agy's settings to apply.
- OpenCode's host config is still loaded; the inline config repeats the rules on the `build` agent and makes it the default, because agent rules come last and the last match wins.
- Each round pays the server start-up again, and a later round resumes the session through `session/resume` or `session/load`.
