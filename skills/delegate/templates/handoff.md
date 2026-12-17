# Task: <one-line goal>

## Context
<Why this unit exists, in two or three sentences. Link the issue if there is one.>

## Scope
- Write only in: <the run's --write paths>
- Read besides those: <the run's --read paths>
- Everything else in the repository is outside this unit; this run cannot read or write it. Do not look for it elsewhere.
- Interface to keep or implement: <signatures, types, errors>

## Done when
<The check that proves it: a test command and its expected result, a behaviour to observe, a file that must exist.>
<With --check on codex/claude: "Verify with the run_check tool: it runs this unit's build and tests and returns the result. Do not run the build yourself.">

## Edge cases
<Spell out what the model would not infer; it follows the spec closely and does not think past it.>
- Matching and routing: <exact match or prefix, and what must not match>
- Empty, error and limit states: <no items, a failed load, boundary values>
- <Anything else this unit can get wrong: translations, locale, time zones, concurrency.>

## Rules
- Follow the repository's `AGENTS.md` (and `CLAUDE.md` when present).
- <Rules from the orchestrator's instructions that the engine would not see.>
- Do not commit, push, merge or open a pull request: leave changes in the working tree. The repository's `.git` is read-only in this run; the orchestrator commits after review. Do not ask questions: nobody answers unattended runs; report any blocker instead.

## Report
List the files changed, the result of the done-when check, and anything left undone or uncertain.
