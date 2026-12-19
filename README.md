# repo-standard

Standalone standard for GitHub repositories: one workflow, formal checks, automatic review tiers and GitHub configuration as code. It has no dependency on `claude-dev-skills` or any other repository. It works with any coding agent and with plain `git`/`gh`.

- `AGENTS.md` is the portable rule file. `CLAUDE.md` imports it for Claude Code. Codex and other tools read `AGENTS.md` and the generated role files configured in `.standard.toml`.
- `standard.py` creates, syncs and checks repositories. A repo consumes the standard through managed files and blocks, not by importing this project.
- Every adopted repo gets git hooks, CI checks, a required `review` status, scripts for issues/worktrees/PRs/merge/cleanup, and a forge setup/audit script for GitHub.

## Contents

- `standard.py`: CLI (`new`, `sync`, `check`, `profiles`).
- `templates/base/`: managed files written into a repo: hooks, checks, workflow scripts, GitHub workflows/templates, role prompts and `AGENTS.md` blocks.
- `skills/`: optional companion Agent Skills kept outside `templates/base/` (including `skills/milestone/` and `skills/delegate/`), installed globally via `scripts/skills/install.sh`.
- `profiles/`: stack profiles. `generic` ships no stack check; add `scripts/check/stack.sh` in the repo for its tests/lint/build.
- `docs/workflow.md`: the flow and invariants.
- `docs/testing.md`: local checks, hooks, CI gates and review tier scope.
- `docs/review.md`: light, standard and deep review tiers.
- `docs/agents.md`: universal agent files and generators.
- `docs/skill/delegate.md`: delegate skill sandbox model and flow diagrams.
- `docs/forge.md`: GitHub rulesets, labels and audit.
- `docs/adr/`: decisions behind the standard.

## New repository

```sh
python3 /path/to/repo-standard/standard.py new ../my-project --name my-project --description "What it is"
cd ../my-project
# create the GitHub repo (private by default) and push dev
gh repo create <owner>/my-project --private --source . --remote origin --push
sh scripts/dev/setup.sh
sh scripts/forge/github.sh setup
sh scripts/forge/github.sh audit
```

`new` refuses a non-empty directory, writes `.standard.toml`, copies and renders managed files, writes `.standard.lock`, generates agent files and initializes git on the integration branch when needed. An existing repo adds a `.standard.toml` (copy the shape from `standard.py` or from a new scratch repo) and runs:

```sh
python3 /path/to/repo-standard/standard.py sync /path/to/repo
python3 /path/to/repo-standard/standard.py check /path/to/repo
```

`sync` updates managed files and `<!-- standard:begin ... -->` blocks, preserves text outside blocks, regenerates agent files and refreshes `.standard.lock`. `check` fails on drift, missing executable bits or stale generated agents. Files or blocks listed in `.standard.toml` `own` are left to the repository.

Optional `.standard.toml` keys customize generated agents and enforcement: `agents`, `[agent_adapters.<target>.<tier>]`, `require_attribution`, `required_checks`, and `own`. See [docs/agents.md](docs/agents.md) and [.standard.toml](.standard.toml).

## Standard checks

CI requires `check` and `review` on protected branches:

- `check`: Conventional Commits, `Refs #n`, optional `Co-Authored-By` / tool attribution (`require_attribution`), PR branch/base/body policy, secret scan, docs links, shell/Python lint, generated-agent drift, `.standard.lock` and `scripts/check/stack.sh`.
- `review`: a verdict on the current head at the tier `scripts/check/review_tier.py` computes from the diff. Light, standard and deep roles come from `.agents/roles/` and are rendered for the configured `agents` targets.

## GitHub protection

`sh scripts/forge/github.sh setup` applies repo settings, labels and rulesets: `repo-standard` for `dev` and `master` (pull requests required, no direct push, no force-push, no deletion, required `check` and `review`, resolved conversations, no bypass actors) and `repo-standard-milestones` for `milestone/*` (same protections without blocking deletion, so finished milestone branches can be deleted). `audit` compares GitHub with `.standard.toml` and exits non-zero on divergence. See [docs/forge.md](docs/forge.md).

## Development

```sh
python3 -m unittest discover -s tests -t tests
python3 standard.py check .
```

Run `standard.py sync .` after changing templates, then commit the managed files and `.standard.lock` together.

## Companion skills

[Milestone](skills/milestone/SKILL.md) turns a plan into linked GitHub issues and helps a fresh agent resume from the published records. Ask it to “plan a milestone for offline reading”, “audit milestone 12” or “resume issue 87”. It includes [milestone](skills/milestone/assets/milestone-template.md) and [issue](skills/milestone/assets/issue-template.md) templates.

`skills/delegate/` provides an orchestrator-neutral multi-engine delegation skill (`opencode`, `codex`, `claude`) that complements the repository workflow without being copied into consumer repos or `.standard.lock`. Install both skills into `~/.agents/skills/` and `~/.claude/skills/` with:

```sh
sh scripts/skills/install.sh
```

See [docs/skill/delegate.md](docs/skill/delegate.md), [skills/delegate/README.md](skills/delegate/README.md) and [docs/agents.md](docs/agents.md).
