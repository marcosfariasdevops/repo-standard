#!/usr/bin/env python3
"""Hand a bounded coding task to OpenCode, Codex or Claude Code at a tier's model.

Runs an orchestrator-neutral delegation loop: optional read-only exploration,
scoped execution inside a sandbox, check/fix iterations, optional independent
review, ledger recording, and committing with audit trailers on the unit branch.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import acp  # noqa: E402
import engines  # noqa: E402
import jobs as background  # noqa: E402
import ledger  # noqa: E402
import scope as scoping  # noqa: E402

NAME = "delegate"
ASSETS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates")
EXPLORE_SCHEMA = os.path.join(ASSETS_DIR, "explore-report.schema.json")
REVIEW_SCHEMA = os.path.join(ASSETS_DIR, "review-report.schema.json")
EXPLORE_RULES = """

## Report format
This is a read-only exploration: change no file. Read only what answers the questions above.
Reply with one JSON object and nothing else, with these keys:
- "summary": what the code does where the task lands, at most five sentences.
- "files": [{"path", "why"}], the files the change would touch or must follow, at most 15.
- "symbols": [{"name", "path", "why"}], the functions, types or routes involved, at most 15.
- "risks": what could break, at most 8 short items.
- "questions": what the planner must decide before the change, at most 5.
- "check": the command that would prove the change done, or null.
"""
BILLING = {"free", "flat", "metered"}
BWRAP_ENGINES = {"opencode", "agy"}
TIER_NAMES = engines.ORDER + ["explore", "review"]
MAX_REVIEWS = 2
REVIEW_DIFF_LIMIT = 60000
DEFAULT_PROTECTED = {"main", "master", "dev", "develop"}
CO_AUTHOR_RE = re.compile(r"^[^<>]+ <[^ <>@]+@[^ <>@]+\.[^ <>@]+>$")


def tiers_path(explicit: str | None = None, env=None, home: str | None = None) -> str:
    env = os.environ if env is None else env
    if explicit:
        return explicit
    for var in ("DELEGATE_TIERS", "CODEX_DELEGATE_TIERS"):
        if env.get(var):
            return env[var]
    home = home or os.path.expanduser("~")
    return os.path.join(home, ".config", "delegate", "tiers.json")


def load_tiers(path: str | None, engine: str = engines.DEFAULT_ENGINE) -> dict:
    """Tier table for one engine from defaults + optional JSON override."""
    if engine not in engines.ENGINE_TIERS:
        raise ValueError(f"unknown engine {engine!r}: choose from {', '.join(engines.ENGINES)}")
    tiers = {name: dict(spec) for name, spec in engines.ENGINE_TIERS[engine].items()}
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        override = data.get(engine, {}) if any(k in engines.ENGINES for k in data) else data
        for name, spec in override.items():
            if name not in tiers:
                raise ValueError(f"unknown tier {name!r} in {path}: use one of {', '.join(engines.ORDER)}")
            tiers[name].update(spec)
    for name, spec in tiers.items():
        if not spec.get("model"):
            raise ValueError(f"tier {name}: no model")
        effort = spec.get("effort")
        if (engine in engines.EFFORT_ENGINES or effort is not None) and effort not in engines.EFFORTS:
            raise ValueError(f"tier {name}: effort {effort!r} is not one of {sorted(engines.EFFORTS)}")
    return tiers


def routing_path(env=None, home: str | None = None) -> str:
    env = os.environ if env is None else env
    if env.get("DELEGATE_ROUTING"):
        return env["DELEGATE_ROUTING"]
    return os.path.join(home or os.path.expanduser("~"), ".config", "delegate", "routing.toml")


def route_entry(item, providers: dict, where: str) -> dict:
    """One model entry: 'provider:model' or {provider, model, effort, co_author}."""
    if isinstance(item, str):
        provider, _, model = item.partition(":")
        effort, co_author = None, None
    else:
        provider = item.get("provider", "")
        model = item.get("model", "")
        effort = item.get("effort")
        co_author = item.get("co_author")
    if not model:
        raise ValueError(f"{where}: {item!r} names no model; write \"provider:model\"")
    if "<" in model:
        raise ValueError(f"{where}: {model!r} is a placeholder; fill in a model the account lists")
    if provider not in providers:
        raise ValueError(f"{where}: unknown provider {provider!r}; add it under [providers.{provider}]")
    p = providers[provider]
    engine = p.get("engine")
    if engine not in engines.ENGINES:
        raise ValueError(f"provider {provider}: engine {engine!r} is not one of {', '.join(engines.ENGINES)}")
    if p.get("billing") not in BILLING:
        raise ValueError(f"provider {provider}: billing {p.get('billing')!r} is not one of {sorted(BILLING)}")
    if engine in engines.EFFORT_ENGINES:
        effort = effort or "medium"
    if effort is not None and effort not in engines.EFFORTS:
        raise ValueError(f"{where}: effort {effort!r} is not one of {sorted(engines.EFFORTS)}")
    transport = acp.check_transport(engine, p.get("transport"), f"provider {provider}")
    co_author = co_author or p.get("co_author")
    if co_author is not None and not CO_AUTHOR_RE.match(co_author.strip()):
        raise ValueError(f"{where}: co_author must be 'Name <email@domain>', got {co_author!r}")
    return {
        "model": model,
        "effort": effort,
        "engine": engine,
        "provider": provider,
        "billing": p["billing"],
        "co_author": co_author.strip() if co_author else None,
        "transport": transport,
    }


def load_routing(path: str, plan: str | None = None, env=None) -> tuple[str, dict]:
    """(profile name, {tier: spec}) from a routing TOML file."""
    env = os.environ if env is None else env
    with open(path, "rb") as fh:
        data = tomllib.load(fh)
    name = plan or env.get("DELEGATE_PLAN") or data.get("active")
    profiles = data.get("profiles") or {}
    if not name:
        raise ValueError(f"{path}: no active profile; set active, DELEGATE_PLAN or --plan")
    if name not in profiles:
        raise ValueError(f"{path}: no profile {name!r}; profiles: {', '.join(sorted(profiles)) or 'none'}")
    tiers = {}
    for tier, items in profiles[name].items():
        if tier not in TIER_NAMES:
            raise ValueError(f"profile {name}: unknown tier {tier!r}; use {', '.join(TIER_NAMES)}")
        items = items if isinstance(items, list) else [items]
        specs = [route_entry(item, data.get("providers") or {}, f"profile {name}, tier {tier}") for item in items]
        if not specs:
            raise ValueError(f"profile {name}, tier {tier}: no model")
        if len({s["engine"] for s in specs}) > 1:
            raise ValueError(f"profile {name}, tier {tier}: all models of a tier must run on one engine")
        if len({s["transport"] for s in specs}) > 1:
            raise ValueError(f"profile {name}, tier {tier}: all models of a tier must use one transport (cli or acp)")
        tiers[tier] = {
            **specs[0],
            "fallback": [s["model"] for s in specs[1:]],
            "fallback_billing": [s["billing"] for s in specs[1:]],
        }
    return name, tiers


def protected_branches(root: str | None) -> set[str]:
    """Protected branch names, combining defaults with .standard.toml when present."""
    protected = set(DEFAULT_PROTECTED)
    if not root:
        return protected
    cfg_path = os.path.join(root, ".standard.toml")
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, "rb") as fh:
                cfg = tomllib.load(fh)
            for key in ("integration_branch", "release_branch"):
                if cfg.get(key):
                    protected.add(str(cfg[key]))
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return protected


def is_protected_branch(branch: str, root: str | None = None) -> bool:
    return branch == "HEAD" or branch in protected_branches(root) or branch.startswith("milestone/")


def trailers(entry: dict, orchestrator: str | None = None, co_author: str | None = None) -> list[tuple[str, str]]:
    """Commit trailers for a delegation run: canonical Co-Authored-By plus AI-* audit metadata."""
    out: list[tuple[str, str]] = []
    author = co_author or entry.get("co_author")
    if author:
        out.append(("Co-Authored-By", author))
    provider = entry.get("provider")
    out.append(("AI-Executor", entry["harness"]))
    for model in entry.get("models") or [entry["model"]]:
        out.append(("AI-Model", f"{provider}/{model}" if provider and not model.startswith(provider + "/") else model))
    if orchestrator:
        out.append(("AI-Orchestrator", orchestrator))
    if entry.get("reviewer"):
        out.append(("AI-Reviewer", entry["reviewer"]))
    out += [
        ("AI-Delegation-ID", entry["id"]),
        ("AI-Attempts", str(entry.get("attempts", 1))),
        ("AI-Validation", ledger.status(entry)),
    ]
    out += [("Fixes-Delegation", d) for d in entry.get("fixes") or []]
    return out


def with_trailers(cwd: str, message: str, pairs: list[tuple[str, str]]) -> str:
    """Add trailers via git interpret-trailers so existing trailers stay intact."""
    cmd = ["git", "-C", cwd, "interpret-trailers", "--if-exists", "addIfDifferent"]
    for key, value in pairs:
        cmd += ["--trailer", f"{key}: {value}"]
    return subprocess.run(cmd, input=message, capture_output=True, text=True, check=True).stdout


def commit_unit(
    cwd: str,
    ledger_root: str,
    entry: dict,
    paths: list[str],
    message: str,
    pairs: list[tuple[str, str]],
) -> tuple[bool, str]:
    """Commit the unit's changes and ledger/handoff on its branch (hooks add Refs #n)."""
    git = ["git", "-C", cwd]
    branch = subprocess.run(git + ["rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True).stdout.strip()
    if is_protected_branch(branch, ledger_root):
        return False, f"not committing on {branch!r}: run the unit on its own branch"
    meta = [
        os.path.relpath(p, cwd)
        for p in (
            ledger.ledger_path(ledger_root),
            os.path.join(ledger_root, ledger.DIR, ".gitignore"),
        )
        + ((ledger.handoff_path(ledger_root, entry["handoff"]),) if entry.get("handoff") else ())
        if os.path.exists(p) and not os.path.relpath(p, cwd).startswith("..")
    ]
    ignored = set(
        subprocess.run(git + ["check-ignore", "--stdin"], input="\n".join(paths), capture_output=True, text=True).stdout.split("\n")
    )
    files = [p for p in paths if p not in ignored] + meta
    add = subprocess.run(git + ["add", "-A", "--", *files], capture_output=True, text=True)
    if add.returncode:
        return False, add.stderr.strip()[-300:]
    done = subprocess.run(
        git + ["commit", "-q", "-F", "-"],
        input=with_trailers(cwd, message, pairs),
        capture_output=True,
        text=True,
    )
    if done.returncode:
        return False, (done.stderr or done.stdout).strip()[-300:]
    return True, subprocess.run(git + ["rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()


def check_billing(spec: dict, allow_paid: bool = False) -> None:
    """Refuse metered (per-token) models unless --allow-paid."""
    if "billing" not in spec:
        return
    for model, billing in [(spec["model"], spec["billing"])] + list(
        zip(spec.get("fallback") or [], spec.get("fallback_billing") or [])
    ):
        if billing == "metered" and not allow_paid:
            raise ValueError(f"{model} is billed per token ({spec.get('provider')}); pass --allow-paid to use it")


def check_free(spec: dict) -> None:
    """OpenCode without a routing profile only uses zero-cost free models unless --allow-paid."""
    if not engines.is_free(spec["model"]):
        raise ValueError(
            f"{spec['model']} is not a free OpenCode model; pick one from --show-models, or pass --allow-paid"
        )


def escalate(tier: str) -> str | None:
    i = engines.ORDER.index(tier)
    return engines.ORDER[i + 1] if i + 1 < len(engines.ORDER) else None


ERROR_LINE = re.compile(
    r"error|fail|exception|traceback|assert|panic|cannot|unresolved|undefined|expected|^\s*at |:\d+(:\d+)?[:)]",
    re.IGNORECASE,
)


def filter_check(output: str, tail: int = 30, limit: int = 4000) -> str:
    """Error-looking lines plus the tail of a check run, deduplicated."""
    lines = output.splitlines()
    keep, seen = [], set()
    for line in [x for x in lines[:-tail] if ERROR_LINE.search(x)] + lines[-tail:]:
        if line.strip() and line not in seen:
            seen.add(line)
            keep.append(line)
    text = "\n".join(keep)
    return text if len(text) <= limit else "...\n" + text[-limit:]


def failure_signature(output: str) -> str:
    errors = [re.sub(r"\d+", "#", x.strip()) for x in output.splitlines() if ERROR_LINE.search(x)]
    return ledger.digest("\n".join(errors or output.splitlines()[-5:]))[:16]


def fix_prompt(check: str, filtered: str, attempt: int, max_attempts: int) -> str:
    return (
        f"The check `{check}` failed after your changes (attempt {attempt} of {max_attempts}). "
        "Find the cause and fix it, within the same scope and rules as before, then report as before.\n\n"
        f"Check output, filtered:\n```\n{filtered}\n```\n"
    )


def diff_of(root: str, paths: list[str]) -> str:
    if not paths:
        return ""
    git = ["git", "-C", root, "-c", "core.quotepath=off"]
    tracked = [
        p for p in subprocess.run(git + ["ls-files", "-z", "--", *paths], capture_output=True, text=True).stdout.split("\0") if p
    ]
    out = (
        subprocess.run(
            git + ["diff", "--no-color", "--no-ext-diff", "HEAD", "--", *tracked],
            capture_output=True,
            text=True,
            errors="replace",
        ).stdout
        if tracked
        else ""
    )
    for rel in sorted(set(paths) - set(tracked)):
        if os.path.isfile(os.path.join(root, rel)):
            out += subprocess.run(
                git + ["diff", "--no-color", "--no-index", "--", "/dev/null", rel],
                cwd=root,
                capture_output=True,
                text=True,
                errors="replace",
            ).stdout
    return out


def diff_stat(patch: str) -> list[tuple[str, int, int]]:
    stats, current = [], None
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            current = [line.rsplit(" b/", 1)[-1], 0, 0]
            stats.append(current)
        elif current and line.startswith("+") and not line.startswith("+++"):
            current[1] += 1
        elif current and line.startswith("-") and not line.startswith("---"):
            current[2] += 1
    return [tuple(s) for s in stats]


def summary(entry: dict, patch: str, text: str, run_path: str, full: bool = False, report_lines: int = 10, files: int = 15) -> str:
    """Compact summary returned to the orchestrator."""
    r, state = entry["result"], ledger.status(entry)
    effort = f"/{entry['effort']}" if entry.get("effort") else ""
    attempts = entry.get("attempts", 1)
    out = [
        f"status: {state}"
        + (f" after {attempts} attempt(s)" if attempts else "")
        + ("" if state in ledger.OK else " - needs orchestrator"),
        f"run: {entry['id']}  {entry['harness']}{'/acp' if entry.get('transport') == 'acp' else ''} "
        f"{entry['model']}{effort}  tier {entry['tier']}  {r.get('secs')}s  "
        f"tokens in {r.get('input_tokens')} cached {r.get('cached_tokens')} out {r.get('output_tokens')}",
    ]
    if entry.get("error"):
        out.append(f"error: {entry['error']}")
    permissions = entry.get("permissions")
    if permissions:
        rejected = permissions.get("rejected") or []
        out.append(f"permissions (acp): {permissions.get('allowed', 0)} allowed, {len(rejected)} rejected")
        out += [f"  rejected: {permission_line(d)}" for d in rejected[:5]]
    review = entry.get("review")
    if review:
        blocking = [f for f in review.get("findings") or [] if f.get("severity") == "blocking"]
        out.append(
            f"review: {review['verdict']} by {review['model']} after {review['rounds']} round(s)"
            + (f", {len(blocking)} blocking" if blocking else "")
            + (f" ({review['error']})" if review.get("error") else "")
        )
        out += [f"  {f.get('file')}:{f.get('line') or '-'}: {f.get('summary')}" for f in blocking[:5]]
    if entry.get("retries") or len(entry.get("models") or []) > 1:
        out.append(f"recovered: {entry.get('retries', 0)} retries, models " + " -> ".join(entry.get("models") or []))
    if entry.get("check"):
        verdict = {True: "pass", False: "fail", None: "not run"}[entry.get("check_passed")]
        out.append(f"check: {verdict}  {entry['check']}")
    if entry.get("scope"):
        breach = entry.get("guard") or []
        out.append("guard: " + ("ok" if not breach else "outside the scope: " + ", ".join(breach)))
        if breach:
            suggestion = scoping.suggest_adjustment(entry["scope"], breach)
            if suggestion["flags"]:
                out.append("suggest (inspect diff first; .agent-scopes.toml is not modified):")
                out.append("  flags: " + " ".join(suggestion["flags"]))
                if suggestion["toml"]:
                    out.append("  toml:")
                    out += ["    " + line for line in suggestion["toml"].splitlines()]
    stat = diff_stat(patch)
    shown = ", ".join(f"{p} +{a}/-{d}" for p, a, d in stat[:files])
    out.append(
        "changed: "
        + (shown + (f" and {len(stat) - files} more" if len(stat) > files else "") if stat else "nothing")
    )
    lines = text.strip().splitlines()
    if full or len(lines) <= report_lines:
        body = lines
    else:
        body = [x[:200] for x in lines[:report_lines]] + [f"... {len(lines) - report_lines} more lines in report.md"]
    out.append("report:")
    out += ["  " + x for x in body] or ["  (none)"]
    out.append(f"artifacts: {run_path}  (ledger.py show {entry['id']} --diff | --log | --check | --report)")
    return "\n".join(out)


def permission_line(decision: dict) -> str:
    """One rejected (or allowed) ACP permission request, for the run report."""
    what = decision.get("command") or ", ".join(decision.get("paths") or []) or decision.get("title") or "-"
    where = f" in {decision['round']}" if decision.get("round") else ""
    return f"{decision.get('kind') or 'unknown'} {what}{where}: {decision.get('reason') or 'rejected'}"


def parse_report(text: str) -> dict | None:
    body = text.strip()
    fence = re.match(r"^```(?:json)?\s*\n(.*)\n```$", body, re.DOTALL)
    body = fence.group(1) if fence else body
    start, end = body.find("{"), body.rfind("}")
    try:
        data = json.loads(body[start : end + 1]) if start >= 0 else None
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def render_report(data: dict, items: int = 15) -> str:
    out = [data.get("summary") or ""]
    for key, title in (("files", "files"), ("symbols", "symbols")):
        rows = data.get(key) or []
        if rows:
            out.append(f"{title}:")
            for r in rows[:items]:
                name = r.get("name")
                where = f"{name} ({r.get('path')})" if name else r.get("path")
                out.append(f"  {where}: {r.get('why', '')}")
    for key in ("risks", "questions"):
        if data.get(key):
            out.append(f"{key}:")
            out += [f"  - {x}" for x in data[key][:items]]
    if data.get("check"):
        out.append(f"check: {data['check']}")
    return "\n".join(x for x in out if x)


TIMEOUT_PROMPT = (
    "This round was stopped at its time limit. Finish the unit with the smallest change that "
    "completes it, without starting anything new, then report as before."
)
FAILURE_KINDS = [
    # why: a soft-denied tool (agy) fails the same way on every retry or model, so it is never retried
    ("denied", re.compile(r"soft-denied|auto-denied", re.IGNORECASE)),
    (
        "session",
        re.compile(
            r"session.{0,40}(not found|invalid|no such|does not exist|unknown)"
            r"|conversation (\S+ )?(not found|does not exist)|could not find conversation",
            re.IGNORECASE,
        ),
    ),
    # why: a sign-in failure never heals by retrying; agy reports it as "authentication failed or timed out"
    ("auth", engines.AUTH_FAILURE),
    ("limit", re.compile(r"free.?limit|usage limit|quota|insufficient|billing|credit", re.IGNORECASE)),
    (
        "transient",
        re.compile(
            r"\b429\b|rate.?limit|overloaded|\b5\d\d\b|timed? ?out|timeout|ECONNRESET|connection"
            r"|network|disconnected|unavailable|temporar",
            re.IGNORECASE,
        ),
    ),
]
BACKOFF = [30, 120, 480]
SLEEP = time.sleep
ENGINE: list[subprocess.Popen] = []


def classify_failure(text: str) -> str:
    return next((kind for kind, pattern in FAILURE_KINDS if pattern.search(text or "")), "other")


def backoff(retries: int, retry_after: float | None = None) -> int:
    return int(retry_after) if retry_after else BACKOFF[min(retries, len(BACKOFF) - 1)]


def kill_engines(wait: bool = True) -> None:
    """SIGKILL every live engine process group; with wait, also reap it, so nothing writes after this returns.

    A signal handler must pass wait=False: Popen.wait() takes a lock the interrupted code may hold.
    """
    for proc in ENGINE:
        if proc.poll() is not None:
            continue
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if wait:
            proc.wait()


def stop_engine(signum, _frame):
    # No wait here: the finally in execute() reaps the engine before the final scan.
    kill_engines(wait=False)
    sys.exit(128 + signum)


SUSPECT_SECRET_VARS = (
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "NPM_TOKEN",
    "PYPI_TOKEN",
    "DOCKER_PASSWORD",
    "STRIPE_SECRET_KEY",
)


def gh_token(env=None) -> str | None:
    """Host GitHub token from DELEGATE_GH_TOKEN, GH_TOKEN, GITHUB_TOKEN or `gh auth token`."""
    env = os.environ if env is None else env
    for key in ("DELEGATE_GH_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        if env.get(key):
            return env[key]
    try:
        proc = subprocess.run(
            ["gh", "auth", "token"], capture_output=True, text=True, env=env, timeout=5
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    token = proc.stdout.strip()
    return token if proc.returncode == 0 and token else None


def child_env(env=None, *, allow_gh: bool = False, sandboxed: bool = True, warn=None) -> dict[str, str]:
    """Environment for engine subprocesses: recursion depth, opt-in token and sanitization."""
    src = os.environ if env is None else env
    base = dict(src)
    try:
        depth = int(base.get("DELEGATE_DEPTH", "0") or "0")
    except ValueError:
        depth = 0
    base["DELEGATE_ACTIVE"] = "1"
    base["DELEGATE_DEPTH"] = str(depth + 1)
    token = gh_token(src) if allow_gh else None
    # why: engines see only GH_TOKEN when opted in, never raw host token variables
    for key in ("DELEGATE_GH_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        base.pop(key, None)
    if token:
        base["GH_TOKEN"] = token
    if sandboxed:
        base.pop("SSH_AUTH_SOCK", None)
        base.pop("DBUS_SESSION_BUS_ADDRESS", None)
    inherited = [key for key in SUSPECT_SECRET_VARS if base.get(key)]
    if inherited:
        message = (
            f"{NAME}: engine inherits unrelated secret environment variable(s): "
            f"{', '.join(inherited)}; unset them if the engine does not need them"
        )
        (warn or (lambda text: print(text, file=sys.stderr)))(message)
    return base


# Google OAuth access and refresh tokens: agy can refresh its token inside the sandbox, where delegate never sees it.
TOKEN_PATTERN = re.compile(r"ya29\.[A-Za-z0-9_-]{20,}|1//0[A-Za-z0-9_-]{20,}")


def redact(text: str, secrets=()) -> str:
    """Replace known secret values and Google OAuth token shapes with `***` before saving or printing engine output."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return TOKEN_PATTERN.sub("***", text)


def current_depth(env=None) -> int:
    raw = (os.environ if env is None else env).get("DELEGATE_DEPTH", "0") or "0"
    try:
        return int(raw)
    except ValueError:
        return 0


def run_engine(
    cmd, cwd: str, timeout: int | None = None, env: dict | None = None
) -> tuple[int, str, str, bool]:
    """One engine round: a CLI argv, or an acp.Launch whose stdout is the round's ACP transcript."""
    if isinstance(cmd, acp.Launch):
        return acp.run(cmd, cwd, timeout, env=env or child_env(), on_start=lambda proc: ENGINE.__setitem__(slice(None), [proc]))
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        text=True,
        errors="replace",
        start_new_session=True,
        env=env or child_env(),
    )
    ENGINE[:] = [proc]
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out, err, False
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, err = proc.communicate()
        return 124, out or "", err or "", True


def review_prompt(handoff: str, check: str | None, patch: str, files: list[str]) -> str:
    cut = len(patch) > REVIEW_DIFF_LIMIT
    task = handoff if len(handoff) <= 6000 else handoff[:6000] + "\n[...]"
    check_line = f"`{check}` passes on this change." if check else "No check was given."
    cut_line = "The diff is cut here; read the changed files themselves: " + ", ".join(files) if cut else ""
    body = patch[:REVIEW_DIFF_LIMIT]
    return f"""# Review a delegated change

Another agent made this change; you did not write it. This is a read-only review: change no file.

## The task it was given
{task}

## Its check
{check_line}

## The change
```diff
{body}
```
{cut_line}

## Report
Report only what blocks the change: a bug, a requirement of the task not met, a change the task did not ask for,
a security problem. Not style, naming or another way to write it; mark anything you mention but would not block on
as minor. Reply with one JSON object and nothing else:
{{"verdict": "pass" or "fail", "findings": [{{"file", "line" (or null), "severity": "blocking" or "minor", "summary"}}],
"notes": ""}}. Fail only with at least one blocking finding.
"""


def review_fix_prompt(findings: list[dict]) -> str:
    lines = [f"- {f.get('file')}:{f.get('line') or '-'}: {f.get('summary')}" for f in findings]
    return (
        "An independent review found blocking problems in your change. Fix them, within the same scope and rules "
        "as before, then report as before.\n\n" + "\n".join(lines) + "\n"
    )


def review_verdict(data: dict | None) -> tuple[str, list[dict]]:
    if not data:
        return "unclear", []
    blocking = [f for f in data.get("findings") or [] if isinstance(f, dict) and f.get("severity") == "blocking"]
    return ("fail" if blocking else "pass"), blocking


def add_usage(totals: dict, r: dict) -> None:
    for k in ("input_tokens", "cached_tokens", "output_tokens", "tool_calls"):
        totals[k] += r.get(k) or 0
    for k in ("cost_usd", "turns"):
        if r.get(k) is not None:
            totals[k] = (totals[k] or 0) + r[k]


def run_check(cwd: str, command: str) -> tuple[bool, str]:
    proc = subprocess.run(
        command,
        shell=True,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        stdin=subprocess.DEVNULL,
    )
    return proc.returncode == 0, proc.stdout


def engine_builders(
    a, cwd: str, unit_scope, check: str | None, explore: bool, mask_file: str | None = None, stage=None, box=None
):
    """Return (build_fn, build_review_fn, parse_fn) or an int exit code on missing binary."""
    write = not a.read_only
    plan = scoping.plan(cwd, unit_scope, read_block=not a.no_read_block) if unit_scope else None

    def over_acp(argv, model_spec, message, thread, write, check):
        return acp_launch(a.engine, argv, model_spec, message, thread, cwd, plan if write else None, write, check)

    if a.engine == "opencode":
        opencode = os.environ.get("OPENCODE_BIN") or shutil.which("opencode")
        bwrap = shutil.which("bwrap")
        if not a.dry_run and not opencode:
            print(f"{NAME}: opencode not found on PATH; install OpenCode, or set OPENCODE_BIN", file=sys.stderr)
            return 3
        if not a.dry_run and not bwrap and not a.no_sandbox:
            print(
                f"{NAME}: bwrap (bubblewrap) not found; it holds an OpenCode run to its scope. "
                "Install it, or pass --no-sandbox to rely on the post-run guard only",
                file=sys.stderr,
            )
            return 3

        def build(model_spec, message, thread=None):
            over = acp.transport_of(model_spec) == "acp"
            cmd = engines.opencode_command(
                opencode or "opencode",
                model_spec,
                message,
                cwd,
                write=write,
                plan=plan,
                sandbox=not a.no_sandbox,
                bwrap=bwrap or "bwrap",
                session=thread,
                mask_file=mask_file,
                acp=over,
            )
            return over_acp(cmd, model_spec, message, thread, write, check) if over else cmd

        def build_review(model_spec, message):
            over = acp.transport_of(model_spec) == "acp"
            cmd = engines.opencode_command(
                opencode or "opencode",
                model_spec,
                message,
                cwd,
                write=False,
                sandbox=not a.no_sandbox,
                bwrap=bwrap or "bwrap",
                mask_file=mask_file,
                acp=over,
            )
            return over_acp(cmd, model_spec, message, None, False, None) if over else cmd

        return build, build_review, engines.parse_opencode_events

    if a.engine == "codex":
        codex = os.environ.get("CODEX_BIN") or shutil.which("codex")
        if not a.dry_run and not codex:
            print(f"{NAME}: codex not found on PATH; install the Codex CLI and log in, or set CODEX_BIN", file=sys.stderr)
            return 3

        def build(model_spec, message, thread=None):
            return engines.codex_command(
                codex or "codex",
                model_spec,
                message,
                cwd,
                write=write,
                plan=plan,
                check=check,
                schema=EXPLORE_SCHEMA if explore else None,
                session=thread,
            )

        def build_review(model_spec, message):
            return engines.codex_command(
                codex or "codex",
                model_spec,
                message,
                cwd,
                write=False,
                schema=REVIEW_SCHEMA,
            )

        return build, build_review, engines.parse_codex_events

    if a.engine == "agy":
        agy = os.environ.get("AGY_BIN") or shutil.which("agy")
        bwrap = shutil.which("bwrap")
        if not a.dry_run and not agy:
            print(f"{NAME}: agy not found on PATH; install the Antigravity CLI and log in, or set AGY_BIN", file=sys.stderr)
            return 3
        if not a.dry_run and not bwrap and not a.no_sandbox:
            print(
                f"{NAME}: bwrap (bubblewrap) not found; it holds an agy run to its scope. "
                "Install it, or pass --no-sandbox to rely on the post-run guard only",
                file=sys.stderr,
            )
            return 3
        if not a.dry_run and not a.no_sandbox and not engines.agy_token_files():
            print(
                f"{NAME}: no agy file token in ~/.gemini/antigravity-cli; {engines.AGY_LOGIN_HINT} "
                "(or point DELEGATE_AGY_TOKEN_FILE at it), or pass --no-sandbox to use the keyring",
                file=sys.stderr,
            )
            return 3

        if not a.dry_run and not a.no_sandbox:
            version = engines.agy_version(
                agy, env=child_env(warn=lambda _text: None), bwrap=bwrap, cwd=cwd, mask_file=mask_file
            )
            drift = engines.agy_version_drift(version)
            if drift:
                print(f"{NAME}: {drift}", file=sys.stderr)
                return 3
            if box is not None:
                box.agy_version = version

        if not a.dry_run and not a.no_sandbox and unit_scope:
            bad = engines.agy_mask_conflicts(
                cwd, list(unit_scope.write) + list(unit_scope.read), writes=list(unit_scope.write)
            )
            if bad:
                print(
                    f"{NAME}: scope path(s) {', '.join(bad)} lie under agy workspace config that the sandbox masks "
                    "or that agy would load from a run that creates it "
                    "(.agents, .agent, _agents, _agent: mcp_config.json, hooks.json, plugins.json, skills.json, plugins/); "
                    "the sandbox keeps them empty and read-only. Edit them by hand, or pass --no-sandbox",
                    file=sys.stderr,
                )
                return 2

        def build(model_spec, message, thread=None):
            over = acp.transport_of(model_spec) == "acp"
            cmd = engines.agy_command(
                agy or "agy",
                model_spec,
                message,
                cwd,
                write=write,
                plan=plan,
                check=check,
                sandbox=not a.no_sandbox,
                bwrap=bwrap or "bwrap",
                session=thread,
                mask_file=mask_file,
                stage=stage,
                box=box.path if box is not None else None,
                schema=EXPLORE_SCHEMA if explore else None,
                acp=over,
            )
            return over_acp(cmd, model_spec, message, thread, write, check) if over else cmd

        def build_review(model_spec, message):
            over = acp.transport_of(model_spec) == "acp"
            cmd = engines.agy_command(
                agy or "agy",
                model_spec,
                message,
                cwd,
                write=False,
                sandbox=not a.no_sandbox,
                bwrap=bwrap or "bwrap",
                mask_file=mask_file,
                stage=stage,
                box=box.path if box is not None else None,
                schema=REVIEW_SCHEMA,
                acp=over,
            )
            return over_acp(cmd, model_spec, message, None, False, None) if over else cmd

        return build, build_review, engines.parse_agy_events

    claude = os.environ.get("CLAUDE_BIN") or shutil.which("claude")
    if not a.dry_run and not claude:
        print(f"{NAME}: claude not found on PATH; install Claude Code and log in, or set CLAUDE_BIN", file=sys.stderr)
        return 3

    def claude_domains():
        domains = list(a.allow_domain)
        if getattr(a, "allow_gh", False) and "api.github.com" not in domains:
            domains.append("api.github.com")
        return domains

    def build(model_spec, message, thread=None):
        return engines.claude_command(
            claude or "claude",
            model_spec,
            message,
            cwd,
            write=write,
            mode=a.permission_mode,
            plan=plan,
            domains=claude_domains(),
            check=check,
            budget=a.max_budget_usd,
            session=thread,
        )

    def build_review(model_spec, message):
        return engines.claude_command(
            claude or "claude",
            model_spec,
            message,
            cwd,
            write=False,
            domains=claude_domains(),
            budget=a.max_budget_usd,
        )

    return build, build_review, engines.parse_claude_events


def acp_launch(engine: str, argv, spec: dict, message: str, session, cwd: str, plan, write: bool, check) -> acp.Launch:
    """The acp.Launch of one round: the sandboxed server argv, the model and effort to select, the prompt, and the
    paths and check its permission answers allow."""
    if engine == "agy":
        model, effort = engines.agy_model(spec)
    else:
        model, _, suffix = spec["model"].partition("#")
        effort = spec.get("effort") or suffix or None
    root = os.path.realpath(cwd)
    if plan is None:
        roots, denied = [root], []
    else:
        roots = [os.path.realpath(os.path.join(cwd, p)) for p in plan["write"] + plan["outputs"]]
        denied = [os.path.realpath(os.path.join(cwd, p)) for p in plan.get("deny_write", []) + plan.get("deny_read", [])]
    # why: .git stays read-only for the server whatever the scope, as bubblewrap holds it
    denied += [os.path.realpath(g) for g in engines.resolve_git_dirs(cwd)]
    env = {}
    if engine == "opencode":
        env = {"OPENCODE_CONFIG_CONTENT": acp.OPENCODE_CONFIG, "OPENCODE_DISABLE_PROJECT_CONFIG": "1"}
    return acp.Launch(
        argv=list(argv),
        prompt=message + acp.rules(check, write),
        model=model,
        effort=effort,
        mode=acp.SESSION_MODES.get(engine),
        session=session,
        write=write,
        check=check,
        write_roots=roots if write else [],
        deny_roots=denied,
        env=env,
        engine=engine,
    )


def parse_round(engine: str, parse, out: str, err: str, structured: bool = False, acp_round: bool = False) -> dict:
    """Parse one engine round; agy also reads stderr, where it reports tools it soft-denied with exit 0.

    structured is set for a round that asked agy for a schema report (--json-schema). An ACP round's out is its
    transcript (acp.parse_transcript), whatever the engine."""
    if acp_round:
        return acp.parse_transcript(out, err, structured=structured)
    return parse(out, err, structured=structured) if engine == "agy" else parse(out)


STATE_MESSAGE = (
    "agy's conversation state failed validation, so none of it was copied back to ~/.gemini/antigravity-cli "
    "and the run failed: "
)


class _SigtermGuard:
    """SIGTERM and SIGINT handler for a sandboxed agy run: the first signal becomes SystemExit (SIGTERM) or
    KeyboardInterrupt (SIGINT) so execute()'s finally copies the run's conversation back and removes the box and
    the token stage; any later one, or one during that cleanup, is held until the previous handlers are back."""

    SIGNALS = (signal.SIGTERM, signal.SIGINT)

    def __init__(self):
        self.fired = False
        self.cleaning = False
        self.pending = None
        self.previous = None

    def __call__(self, signum, _frame):
        if self.fired or self.cleaning:
            self.pending = signum
            return
        self.fired = True
        if signum == signal.SIGINT:
            raise KeyboardInterrupt
        raise SystemExit(128 + signum)

    def install(self) -> bool:
        self.previous = {}
        try:
            for signum in self.SIGNALS:
                # why: a signal the parent ignores (a run started with `&` from a script ignores SIGINT) stays
                # ignored, so the run never ends on a signal it was never meant to receive
                if signal.getsignal(signum) is signal.SIG_IGN:
                    continue
                self.previous[signum] = signal.signal(signum, self)
        except ValueError:  # why: not the main thread; job mode installs its own handler
            return False
        return True

    def restore(self) -> None:
        for signum, previous in self.previous.items():
            signal.signal(signum, previous)
        if self.pending is not None and not self.fired:
            # why: a signal during cleanup on a normal exit still ends the process, now through the old handler
            signal.raise_signal(self.pending)


def _quarantine_note(paths, where) -> str:
    """Name the quarantined entries and, whenever one was copied there, the quarantine dir.

    why: a copy whose source could not be deleted is in `where` though `paths` leaves it out"""
    notes = [", ".join(paths)] if paths else []
    if where:
        notes.append(f"moved to {where}" if paths else f"copies in {where}")
    return "; ".join(notes)


def execute(a, spec, prompt, cwd, ledger_root, unit_scope, check, replay_of=None, session=None) -> int:
    bwrapped = a.engine in BWRAP_ENGINES and not a.no_sandbox
    tokens = engines.agy_token_files() if a.engine == "agy" and bwrapped and not a.dry_run else []
    stage, box, refused, code = None, None, [], 1
    if tokens:
        # why: only a run of delegate before #77 left journals; its host conversations/ and brain/ were writable
        recovered, where = engines.agy_recover()
        if recovered or where:
            print(
                f"{NAME}: an earlier sandboxed agy run (delegate before #77) was killed before its scan; quarantined "
                "entries host agy could load that appeared during it (move back any your own agy session made): "
                + _quarantine_note(recovered, where),
                file=sys.stderr,
            )
    mask_file = engines.make_mask_file() if bwrapped else None
    guard = _SigtermGuard() if tokens else None
    installed = guard.install() if guard else False
    try:
        if tokens:
            overlap = engines.agy_runtime_overlaps(cwd, list(unit_scope.write) + list(unit_scope.read) if unit_scope else [])
            if overlap:
                print(
                    f"{NAME}: the cwd or scope path(s) {', '.join(overlap)} overlap $XDG_RUNTIME_DIR, which holds the "
                    "private state of sandboxed agy runs; the sandbox could not mask it. Use another --cwd or scope",
                    file=sys.stderr,
                )
                code = 2
                return code
            try:
                box = engines.agy_box_open(session=session)
                stage = engines.agy_state_stage()
                if box.host_extra:
                    print(
                        f"{NAME}: the host copy of agy conversation {session} has schema rows agy "
                        f"{engines.AGY_DB_SCHEMA_VERSION} does not write; they were already on the host, so this resume "
                        "may keep them unchanged: " + ", ".join(box.host_extra) + ". A plain row can still hold a CHECK, a "
                        "DEFAULT expression or an expression index: review that db if these rows are unexpected",
                        file=sys.stderr,
                    )
            except engines.AgyStateError as error:
                print(f"{NAME}: {error}", file=sys.stderr)
                code = 3
                return code
        code = _execute(
            a,
            spec,
            prompt,
            cwd,
            ledger_root,
            unit_scope,
            check,
            replay_of=replay_of,
            session=session,
            mask_file=mask_file,
            stage=stage,
            box=box,
        )
    finally:
        if guard is not None:
            guard.cleaning = True  # why: a repeated SIGTERM or SIGINT must not cut the copy-back or the removals
        try:
            # why: the engine must be dead before the copy-back, or it could change the box while it is validated
            kill_engines()
            if box is not None:
                copied, refused, kept, failed = engines.agy_copy_back(box)
                new = [p for p in refused if p not in box.reported]
                if new:
                    print(f"{NAME}: {STATE_MESSAGE}" + ", ".join(new), file=sys.stderr)
                if failed:
                    refused = failed
                    print(
                        f"{NAME}: copying agy conversation {box.session} back to ~/.gemini/antigravity-cli failed: "
                        + ", ".join(failed)
                        + ("; already replaced on the host: " + ", ".join(copied) if copied else "; nothing was replaced"),
                        file=sys.stderr,
                    )
                if kept:
                    print(
                        f"{NAME}: kept the host copy of agy conversation {box.session} and discarded the run's, so "
                        "--continue cannot resume this run's last round: " + ", ".join(kept),
                        file=sys.stderr,
                    )
        finally:
            try:
                if stage is not None:
                    shutil.rmtree(stage, ignore_errors=True)
                if box is not None and not engines.agy_box_remove(box.path):
                    print(
                        f"{NAME}: could not remove the agy box {box.path}; it stays private in $XDG_RUNTIME_DIR, where "
                        "nothing loads it, until logout or reboot (chmod -R u+rwx it, then remove it)",
                        file=sys.stderr,
                    )
            finally:
                # why: the mask file and the signal handlers must be restored whatever the removals did
                if mask_file is not None:
                    try:
                        os.unlink(mask_file)
                    except FileNotFoundError:
                        pass
                if installed:
                    guard.restore()
    return 4 if refused and code == 0 else code


def _execute(
    a, spec, prompt, cwd, ledger_root, unit_scope, check, replay_of=None, session=None, mask_file=None, stage=None, box=None
) -> int:
    write = not a.read_only
    explore = getattr(a, "explore", False)
    if explore:
        prompt += EXPLORE_RULES
    if a.engine == "opencode":
        if "billing" in spec:
            check_billing(spec, a.allow_paid)
        elif not a.allow_paid:
            for model in [spec["model"]] + list(spec.get("fallback") or []):
                check_free({"model": model})
    else:
        check_billing(spec, a.allow_paid)

    built = engine_builders(a, cwd, unit_scope, check, explore, mask_file=mask_file, stage=stage, box=box)
    if isinstance(built, int):
        return built
    build, build_review, parse = built

    allow_gh = bool(getattr(a, "allow_gh", False))
    if allow_gh and a.engine == "codex" and unit_scope is not None:
        print(
            f"{NAME}: --allow-gh does nothing for scoped codex: permissions.delegate.network.enabled=false; "
            "GH_TOKEN not injected",
            file=sys.stderr,
        )
        allow_gh = False

    cmd = build(spec, prompt, session)
    if a.dry_run:
        if isinstance(cmd, acp.Launch):
            effort = f" effort {cmd.effort}" if cmd.effort else ""
            print(" ".join(cmd.argv) + f"  # ACP: model {cmd.model}{effort}, prompt <handoff>")
        else:
            print(" ".join(cmd[:-1] + ["<handoff>"]))
        return 0
    if isinstance(cmd, acp.Launch) and a.engine == "agy" and a.no_sandbox:
        print(
            f"{NAME}: agy acp takes no --settings, and without the sandbox delegate does not write its session "
            "settings; agy runs with the host settings.json, and only the requests it sends are answered from the scope",
            file=sys.stderr,
        )
    sandboxed = not a.no_sandbox if a.engine in BWRAP_ENGINES else True
    engine_env = child_env(allow_gh=allow_gh, sandboxed=sandboxed)
    if a.engine == "opencode" and unit_scope is not None:
        engine_env["OPENCODE_DISABLE_PROJECT_CONFIG"] = "1"
        engine_env["OPENCODE_CONFIG_CONTENT"] = '{"mcp":{}}'
    if a.engine == "agy":
        engine_env.update(engines.AGY_ENV)
        engine_env.update(engines.AGY_GIT_ENV)
        for key in engines.AGY_GIT_UNSET:
            engine_env.pop(key, None)
        if sandboxed:
            engine_env.update(engines.AGY_SANDBOX_ENV)
    secrets = tuple({engine_env[k] for k in ("GH_TOKEN", "GITHUB_TOKEN") if engine_env.get(k)})
    secrets += engines.agy_token_secrets(stage)
    if ledger_root is None or a.no_ledger:
        if isinstance(cmd, acp.Launch):
            rc, out, err, _ = run_engine(cmd, cwd, a.timeout or None, env=engine_env)
            proc = subprocess.CompletedProcess(cmd.argv, rc, out, err)
        else:
            proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=engine_env)
        result = parse_round(a.engine, parse, proc.stdout, proc.stderr, structured=explore, acp_round=isinstance(cmd, acp.Launch))
        for decision in result.get("permissions") or []:
            if not decision.get("allow"):
                print(f"{NAME}: rejected {permission_line(decision)}", file=sys.stderr)
        if box is not None:
            box.session = result.get("session_id") or session  # why: execute() copies it back and validates it
        print(redact(result["text"], secrets))
        if result.get("failed") and not proc.returncode:
            print(f"{NAME}: {redact(result['error'] or 'engine failed', secrets)}", file=sys.stderr)
            return 1
        return proc.returncode

    entry = ledger.new_entry(
        a.engine,
        a.tier,
        spec,
        read_only=a.read_only,
        base=ledger.head(cwd),
        handoff=None if a.no_handoff else ledger.save_handoff(ledger_root, prompt),
        scope=unit_scope,
        read_block=not a.no_read_block,
        check=check,
        replay_of=replay_of,
    )
    entry.update(
        {
            "status": None,
            "attempts": 0,
            "kind": "explore" if explore else "change",
            "continues": getattr(a, "continue_from", None),
            "rounds": 0,
            "retries": 0,
            "models": [spec["model"]],
            "plan": getattr(a, "plan_name", None),
            "provider": spec.get("provider"),
            "billing": spec.get("billing"),
            "co_author": a.co_author or spec.get("co_author"),
            "unit": getattr(a, "unit_id", None),
            "job": os.environ.get("DELEGATE_JOB"),
            "fixes": getattr(a, "fixes", None) or [],
        }
    )
    if entry["transport"] == "acp":
        entry["permissions"] = {"allowed": 0, "rejected": []}

    def note_permissions(result: dict, where: str) -> None:
        """Count the allowed ACP permission requests and keep every rejected one (redacted) in the ledger."""
        decisions = result.pop("permissions", None) or []
        if not decisions:
            return
        record = entry.setdefault("permissions", {"allowed": 0, "rejected": []})
        for decision in decisions:
            if decision.get("allow"):
                record["allowed"] += 1
            elif len(record["rejected"]) < 50:
                record["rejected"].append(json.loads(redact(json.dumps({**decision, "round": where}), secrets)))
    before = scoping.snapshot(cwd)
    started = time.monotonic()
    totals = {"input_tokens": 0, "cached_tokens": 0, "output_tokens": 0, "cost_usd": None, "turns": None, "tool_calls": 0}
    events, stderr, check_log, text, seen = [], "", "", "", set()
    fallbacks, current, message, timed_out_once = list(spec.get("fallback") or []), dict(spec), prompt, False
    code, last_failure = 0, ""
    max_attempts = max(1, a.max_attempts)
    review_spec = getattr(a, "review_spec", None) or spec
    wants_review = write and not explore and (
        getattr(a, "review", "auto") == "always"
        or (getattr(a, "review", "auto") == "auto" and a.tier == "hard")
    )
    reviews: list[str] = []

    def check_state() -> bool:
        """Fail the run, before any commit, when its own agy conversation would be refused at copy-back."""
        if box is None:
            return False
        box.session = session
        problems = engines.agy_box_problems(box)
        if problems:
            entry["persisted"] = sorted(set(entry.get("persisted", []) + problems))
            entry["status"] = "persisted"
            box.reported.update(problems)
        return bool(problems)

    def review_round():
        if not wants_review:
            return None
        paths = scoping.run_changed(cwd, before)
        if not paths:
            return None
        patch_now = diff_of(cwd, paths)
        rcmd = build_review(review_spec, review_prompt(prompt, check, patch_now, paths))
        rcode, rout, rerr, _ = run_engine(rcmd, cwd, a.timeout or None, env=engine_env)
        r = parse_round(a.engine, parse, rout, rerr, structured=True, acp_round=isinstance(rcmd, acp.Launch))
        note_permissions(r, f"review {len(reviews) + 1}")
        if r.pop("failed", False) and not rcode:
            rcode = 1
        r["text"] = redact(r["text"], secrets)
        rerr = redact(rerr, secrets)
        data = parse_report(r["text"])
        verdict, blocking = review_verdict(data if not rcode else None)
        reviews.append(verdict)
        ledger.save_artifact(ledger_root, entry["id"], f"review-{len(reviews)}.md", r["text"] or rerr)
        entry["reviewer"] = f"{a.engine}/{review_spec['model']}"
        entry["review"] = {
            "verdict": verdict,
            "rounds": len(reviews),
            "model": review_spec["model"],
            "tokens": (r.get("input_tokens") or 0) + (r.get("output_tokens") or 0),
            "findings": (data or {}).get("findings", [])[:10] if data else [],
            "error": redact(r.get("error") or rerr.strip()[-200:], secrets) if rcode else None,
        }
        if verdict == "fail" and session and len(reviews) < MAX_REVIEWS:
            return review_fix_prompt(blocking)
        if verdict == "fail":
            entry["status"] = "review_failed"
        return None

    while True:
        entry["rounds"] += 1
        code, out, err, timed_out = run_engine(cmd, cwd, a.timeout or None, env=engine_env)
        events.append(redact(out, secrets))
        stderr += redact(err, secrets)
        result = parse_round(a.engine, parse, out, err, structured=explore, acp_round=isinstance(cmd, acp.Launch))
        note_permissions(result, f"round {entry['rounds']}")
        # why: agy exits 0 on a soft-denied tool; its parser marks such a round failed
        if result.pop("failed", False) and not code:
            code = 1
        round_text = result.pop("text")
        if round_text:
            text = redact(round_text, secrets)
        session = result.get("session_id") or session
        error, retry_after = result.pop("error", None), result.pop("retry_after", None)
        entry["error"] = (error or (err.strip().splitlines() or [""])[-1] if code else None) or None
        entry["error"] = redact(entry["error"], secrets)[:300] if entry["error"] else None
        add_usage(totals, result)
        entry["guard"] = scoping.guard(cwd, unit_scope, before) if unit_scope else []
        if entry["guard"]:
            entry["status"] = "scope_breach"
            break
        if check_state():
            break
        if timed_out:
            if session and not timed_out_once:
                timed_out_once, message = True, TIMEOUT_PROMPT
                cmd = build(current, message, session)
                continue
            entry["status"] = "timeout"
            break
        if code:
            kind = classify_failure(f"{error or ''}\n{err[-2000:]}")
            if kind == "session" and session and entry["retries"] < a.max_retries:
                entry["retries"] += 1
                session = None
                message = prompt + (f"\n\nAn earlier round failed:\n{last_failure}" if last_failure else "")
                cmd = build(current, message)
                continue
            wait = backoff(entry["retries"], retry_after)
            if kind == "transient" and entry["retries"] < a.max_retries and wait <= a.max_wait:
                entry["retries"] += 1
                print(f"{NAME}: {entry['error'] or 'engine failed'}; retrying in {wait}s", file=sys.stderr)
                SLEEP(wait)
                continue
            if kind in ("transient", "limit") and fallbacks:
                current = {**current, "model": fallbacks.pop(0)}
                entry["models"].append(current["model"])
                print(f"{NAME}: {entry['error'] or 'engine failed'}; falling back to {current['model']}", file=sys.stderr)
                cmd = build(current, message, session)
                continue
            entry["status"] = "engine_error"
            break
        entry["attempts"] += 1
        attempt = entry["attempts"]
        if not check:
            entry["status"] = "unchecked"
            fix = review_round()
            if fix is None:
                break
            message = fix
            cmd = build(current, message, session)
            continue
        passed, output = run_check(cwd, check)
        output = redact(output, secrets)
        check_log += f"$ {check}    # attempt {attempt}\n{output}\n"
        entry["check_passed"] = passed
        if passed:
            entry["status"] = "passed"
            fix = review_round()
            if fix is None:
                break
            message = fix
            cmd = build(current, message, session)
            continue
        signature = failure_signature(output)
        if signature in seen:
            entry["status"] = "no_progress"
            break
        seen.add(signature)
        if attempt == max_attempts or not session:
            entry["status"] = "check_failed"
            break
        last_failure = filter_check(output)
        message = fix_prompt(check, last_failure, attempt, max_attempts)
        cmd = build(current, message, session)

    check_state()  # why: a fix round after the last check may have changed the conversation
    totals.update({"exit": code, "secs": round(time.monotonic() - started, 1), "session_id": session})
    entry["result"] = totals
    changed = scoping.run_changed(cwd, before)
    entry["size"] = {"handoff_chars": len(prompt), **ledger.written(cwd, changed)}
    patch = redact(diff_of(cwd, changed), secrets)
    rid = entry["id"]
    ledger.save_artifact(ledger_root, rid, "events.jsonl", "".join(events))
    ledger.save_artifact(ledger_root, rid, "report.md", text)
    # why: a failed run's text must not pass for a structured report; report.md keeps the raw text
    report = parse_report(text) if explore and ledger.status(entry) in ledger.OK else None
    if report:
        ledger.save_artifact(ledger_root, rid, "report.json", json.dumps(report, indent=2))
        text = render_report(report)
    ledger.save_artifact(ledger_root, rid, "diff.patch", patch)
    if check_log:
        ledger.save_artifact(ledger_root, rid, "check.log", check_log)
    if stderr:
        ledger.save_artifact(ledger_root, rid, "stderr.log", stderr)
    path = ledger.record(ledger_root, entry)
    committed = None
    if getattr(a, "commit", None) and ledger.status(entry) in ledger.OK and write and changed:
        message = a.commit + (f"\n\n{a.commit_body}" if a.commit_body else "") + "\n"
        pairs = trailers(entry, a.orchestrator, a.co_author)
        committed = commit_unit(cwd, ledger_root, entry, changed, message, pairs)
    if a.json:
        print(json.dumps({**entry, "text": text}, indent=2, sort_keys=True))
    else:
        print(
            summary(
                entry,
                patch,
                text,
                os.path.relpath(ledger.run_dir(ledger_root, rid), ledger_root),
                full=a.full or bool(report),
                report_lines=60 if explore else 10,
            )
        )
        if committed:
            print(f"commit: {committed[1]}" if committed[0] else f"commit: not made: {committed[1]}")
        if code and stderr:
            print(stderr[-2000:], file=sys.stderr)
    print(f"{NAME}: ledger entry {rid} in {os.path.relpath(path, ledger_root)}", file=sys.stderr)
    if entry["guard"]:
        print(f"{NAME}: changed outside the write scope: " + ", ".join(entry["guard"]), file=sys.stderr)
        return 4
    if entry.get("persisted"):
        print(f"{NAME}: {STATE_MESSAGE}" + ", ".join(entry["persisted"]), file=sys.stderr)
        return 4
    if entry["status"] == "timeout":
        print(f"{NAME}: the engine ran past --timeout {a.timeout}s", file=sys.stderr)
        return 124
    if code:
        return code
    if entry["check_passed"] is False:
        print(f"{NAME}: the check failed ({entry['status']}): {check}", file=sys.stderr)
        return 5
    if entry["status"] == "review_failed":
        print(f"{NAME}: the review still finds blocking problems; see {ledger.run_dir(ledger_root, rid)}", file=sys.stderr)
        return 7
    if committed and not committed[0]:
        return 6
    return 0


def tier_spec(tiers: dict, a) -> dict:
    return {
        **tiers[a.tier],
        **({"model": a.model} if a.model else {}),
        **({"effort": a.effort} if a.effort else {}),
    }


def default_engine(env=None) -> str:
    env = os.environ if env is None else env
    engine = env.get("DELEGATE_ENGINE") or engines.DEFAULT_ENGINE
    if engine not in engines.ENGINES:
        raise ValueError(f"DELEGATE_ENGINE {engine!r} is not one of {', '.join(engines.ENGINES)}")
    return engine


def replay(a, root: str) -> int:
    entry = ledger.find(root, a.replay)
    if not entry:
        raise ValueError(f"no ledger entry {a.replay}")
    if not entry.get("base"):
        raise ValueError(f"entry {a.replay} has no base commit to replay from")
    prompt = ledger.load_handoff(root, entry["handoff"] or "")
    a.tier = a.tier or entry["tier"]
    a.engine = a.engine or (entry["harness"] if entry["harness"] in engines.ENGINES else default_engine())
    tiers = load_tiers(tiers_path(a.tiers), a.engine)
    spec = tier_spec(tiers, a)
    if not (a.model or a.effort) and entry["harness"] == a.engine and a.tier == entry["tier"]:
        spec = {
            "model": entry["model"],
            "effort": entry.get("effort"),
            **({"billing": entry["billing"]} if entry.get("billing") else {}),
            **({"provider": entry["provider"]} if entry.get("provider") else {}),
        }
    a.co_author = a.co_author or entry.get("co_author")
    recorded = entry.get("scope") or {}
    unit_scope = scoping.Scope(
        recorded.get("write", []) + a.write,
        recorded.get("read", []) + a.read,
        name=recorded.get("name"),
    )
    a.no_read_block = a.no_read_block or (bool(recorded) and not entry.get("read_block"))
    a.read_only = a.read_only or entry.get("read_only", False)
    check = a.check or entry.get("check")
    with ledger.worktree_at(root, entry["base"], setup=a.setup) as tree:
        return execute(a, spec, prompt, tree, root, unit_scope or None, check, replay_of=entry["id"])


def continued_entry(a) -> dict:
    try:
        root = scoping.repo_root(os.path.abspath(a.cwd))
    except ValueError:
        raise ValueError("--continue needs a git repository")
    entry = ledger.find(root, a.continue_from)
    if not entry:
        raise ValueError(f"no ledger entry {a.continue_from}")
    if entry["harness"] not in engines.ENGINES:
        raise ValueError(f"entry {a.continue_from} ran on {entry['harness']}, not an engine of this skill")
    if not (entry.get("result") or {}).get("session_id"):
        raise ValueError(f"entry {a.continue_from} recorded no session to continue")
    if a.engine and a.engine != entry["harness"]:
        raise ValueError(f"entry {a.continue_from} ran on {entry['harness']}; a session cannot move to {a.engine}")
    return entry


UNIT_KEYS = {
    "id",
    "goal",
    "fixes",
    "tier",
    "engine",
    "model",
    "effort",
    "plan",
    "handoff",
    "handoff_file",
    "explore",
    "read_only",
    "continue",
    "allow_gh",
    "scope",
    "write",
    "read",
    "check",
    "depends_on",
    "max_attempts",
    "timeout",
    "review",
    "commit",
    "commit_body",
    "co_author",
    "cwd",
    "on_fail",
}


def load_unit(path: str) -> dict:
    with open(path, "rb") as fh:
        unit = tomllib.load(fh)
    unknown = set(unit) - UNIT_KEYS
    if unknown:
        raise ValueError(f"{path}: unknown key(s) {', '.join(sorted(unknown))}; known: {', '.join(sorted(UNIT_KEYS))}")
    for key in ("id", "tier"):
        if not unit.get(key):
            raise ValueError(f"{path}: {key} is required")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", unit["id"]):
        raise ValueError(f"{path}: id {unit['id']!r} may hold only letters, digits, '.', '_' and '-'")
    if bool(unit.get("handoff")) == bool(unit.get("handoff_file")):
        raise ValueError(f"{path}: give the handoff inline (handoff) or as a file (handoff_file), one of them")
    if unit.get("on_fail", "stop") not in ("stop", "next-tier"):
        raise ValueError(f"{path}: on_fail is stop or next-tier")
    return unit


def unit_argv(unit: dict, path: str, prompt_file: str) -> list[str]:
    here = os.path.dirname(os.path.abspath(path))
    argv = [unit["tier"], "--prompt-file", prompt_file]
    for key, flag in (
        ("engine", "--engine"),
        ("model", "--model"),
        ("effort", "--effort"),
        ("plan", "--plan"),
        ("scope", "--scope"),
        ("check", "--check"),
        ("max_attempts", "--max-attempts"),
        ("timeout", "--timeout"),
        ("review", "--review"),
        ("commit", "--commit"),
        ("commit_body", "--commit-body"),
        ("co_author", "--co-author"),
    ):
        if unit.get(key) is not None:
            argv += [flag, str(unit[key])]
    for key, flag in (("write", "--write"), ("read", "--read"), ("fixes", "--fixes")):
        for value in unit.get(key) or []:
            argv += [flag, value]
    for key, flag in (("explore", "--explore"), ("read_only", "--read-only"), ("allow_gh", "--allow-gh")):
        if unit.get(key):
            argv.append(flag)
    if unit.get("cwd"):
        argv += ["--cwd", os.path.normpath(os.path.join(here, unit["cwd"]))]
    return argv


def latest_of_unit(root: str, unit_id: str) -> dict | None:
    found = [e for e in ledger.entries(root) if e.get("unit") == unit_id]
    return found[-1] if found else None


def failure_note(root: str, entry: dict) -> str:
    lines = [
        "## An earlier run of this unit failed",
        f"It ran at tier {entry['tier']} on {entry['model']} and ended as {ledger.status(entry)}. Its changes are "
        "still in the working tree: start from them, keep what is right, fix what is not.",
    ]
    for f in (entry.get("review") or {}).get("findings") or []:
        if f.get("severity") == "blocking":
            lines.append(f"- review: {f.get('file')}:{f.get('line') or '-'}: {f.get('summary')}")
    log = os.path.join(ledger.run_dir(root, entry["id"]), "check.log")
    if os.path.isfile(log):
        with open(log, encoding="utf-8", errors="replace") as fh:
            lines += ["", "Check output, filtered:", "```", filter_check(fh.read(), tail=20, limit=2000), "```"]
    return "\n".join(lines) + "\n"


def run_unit(path: str, extra: list[str]) -> int:
    unit = load_unit(path)
    here = os.path.dirname(os.path.abspath(path))
    if unit.get("handoff_file"):
        prompt_file = os.path.normpath(os.path.join(here, unit["handoff_file"]))
    else:
        fd, prompt_file = tempfile.mkstemp(prefix=f"delegate-{unit['id']}-", suffix=".md")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(unit["handoff"])
    argv = unit_argv(unit, path, prompt_file)
    both = argv + extra
    cwd = next((both[i + 1] for i in range(len(both) - 2, -1, -1) if both[i] == "--cwd"), os.getcwd())
    if unit.get("continue"):
        prior = latest_of_unit(scoping.repo_root(cwd), unit["continue"])
        if not prior:
            raise ValueError(f"unit {unit['id']}: no run of unit {unit['continue']} to continue")
        argv += ["--continue", prior["id"]]
    tier, temps = unit["tier"], [] if unit.get("handoff_file") else [prompt_file]
    try:
        while True:
            code = main(argv + extra, unit_id=unit["id"])
            up = escalate(tier) if tier in engines.ORDER else None
            if code not in (5, 7) or unit.get("on_fail", "stop") != "next-tier" or not up:
                return code
            root = scoping.repo_root(cwd)
            fd, escalated = tempfile.mkstemp(prefix=f"delegate-{unit['id']}-{up}-", suffix=".md")
            temps.append(escalated)
            with open(argv[2], encoding="utf-8") as src, os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(src.read() + "\n" + failure_note(root, latest_of_unit(root, unit["id"])))
            print(f"{NAME}: unit {unit['id']} failed at {tier}; running it again at {up}", file=sys.stderr)
            argv = [up, "--prompt-file", escalated] + [
                x for i, x in enumerate(argv[3:], 3) if x != "--continue" and argv[i - 1] != "--continue"
            ]
            tier = up
    finally:
        for tpath in temps:
            os.unlink(tpath)


def batch_files(paths: list[str]) -> list[str]:
    files = []
    for path in paths:
        if os.path.isdir(path):
            files += sorted(os.path.join(path, f) for f in os.listdir(path) if f.endswith(".toml"))
        else:
            files.append(path)
    return files


def batch_plan(files: list[str], cwd: str) -> tuple[dict, list[str]]:
    units: dict[str, dict] = {}
    for path in files:
        unit = load_unit(path)
        if unit["id"] in units:
            raise ValueError(f"unit {unit['id']} is in {units[unit['id']]['path']} and {path}")
        here = os.path.dirname(os.path.abspath(path))
        unit.update(
            path=os.path.abspath(path),
            tree=os.path.normpath(os.path.join(here, unit["cwd"])) if unit.get("cwd") else os.path.abspath(cwd),
        )
        units[unit["id"]] = unit
    for unit in units.values():
        for dep in unit.get("depends_on") or []:
            if dep not in units:
                raise ValueError(f"unit {unit['id']} depends on {dep}, which is not in the batch")
    order, done = [], set()
    while len(order) < len(units):
        ready = [u for u in units if u not in done and set(units[u].get("depends_on") or []) <= done]
        if not ready:
            left = sorted(set(units) - done)
            raise ValueError(f"the batch has a dependency cycle among {', '.join(left)}")
        for u in ready:
            order.append(u)
            done.add(u)
    return units, order


def write_paths(unit: dict) -> list[str] | None:
    return [p.strip("/") for p in unit.get("write") or []] or None


def clash(a: dict, b: dict) -> bool:
    if a["tree"] == b["tree"]:
        return True
    pa, pb = write_paths(a), write_paths(b)
    if pa is None or pb is None:
        return False
    return any(x == y or x.startswith(y + "/") or y.startswith(x + "/") for x in pa for y in pb)


def batch_flags(raw: list[str]) -> list[str]:
    out, i = [], 0
    while i < len(raw):
        if raw[i] == "--batch":
            i += 1
            while i < len(raw) and not raw[i].startswith("--"):
                i += 1
        elif raw[i] in ("--parallel", "--cwd"):
            i += 2
        else:
            out.append(raw[i])
            i += 1
    return out


def run_batch(a, raw: list[str]) -> int:
    cwd = os.path.abspath(a.cwd)
    units, order = batch_plan(batch_files(a.batch), cwd)
    root = scoping.repo_root(cwd)
    ledger.ignore_runs(root)
    name = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S")
    logs = os.path.join(root, ledger.DIR, "runs", "batch", name)
    os.makedirs(logs, exist_ok=True)
    flags = batch_flags(raw)
    pending, running, results = list(order), {}, {}
    while pending or running:
        for uid in list(pending):
            deps = units[uid].get("depends_on") or []
            if any(results.get(d, {}).get("state") in ("failed", "blocked") for d in deps):
                results[uid] = {"state": "blocked", "exit": None}
                pending.remove(uid)
                continue
            if not all(results.get(d, {}).get("state") == "passed" for d in deps):
                continue
            if len(running) >= max(1, a.parallel) or any(clash(units[uid], units[r]) for r in running):
                continue
            log = open(os.path.join(logs, f"{uid}.log"), "w", encoding="utf-8")
            proc = subprocess.Popen(
                [sys.executable, os.path.abspath(__file__), "--unit", units[uid]["path"], *flags],
                cwd=units[uid]["tree"],
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
            running[uid] = (proc, log)
            pending.remove(uid)
            print(f"{NAME}: batch {name}: started {uid}", file=sys.stderr, flush=True)
        for uid, (proc, log) in list(running.items()):
            if proc.poll() is not None:
                log.close()
                results[uid] = {"state": "passed" if proc.returncode == 0 else "failed", "exit": proc.returncode}
                del running[uid]
                print(f"{NAME}: batch {name}: {uid} {results[uid]['state']}", file=sys.stderr, flush=True)
        if running:
            time.sleep(0.2)
    rel = os.path.relpath(logs, root)
    print(
        f"batch {name}: "
        + ", ".join(f"{s} {sum(1 for r in results.values() if r['state'] == s)}" for s in ("passed", "failed", "blocked"))
    )
    for uid in order:
        r = results[uid]
        first = ""
        lpath = os.path.join(logs, f"{uid}.log")
        if os.path.isfile(lpath):
            with open(lpath, encoding="utf-8", errors="replace") as fh:
                first = next((x.strip() for x in fh if x.startswith(("status:", "commit:"))), "")
        print(
            f"  {uid}: {r['state']}"
            + (f" (exit {r['exit']})" if r["exit"] else "")
            + (f"  {first}" if first else "")
        )
    print(f"logs: {rel}/<unit>.log")
    return 0 if all(r["state"] == "passed" for r in results.values()) else 1


def without(argv: list[str], flag: str, takes_value: bool = False) -> list[str]:
    out, skip = [], False
    for x in argv:
        if skip:
            skip = False
        elif x == flag:
            skip = takes_value
        else:
            out.append(x)
    return out


def run_as_job(a, raw: list[str], unit_id: str | None) -> int:
    root = scoping.repo_root(os.path.abspath(a.cwd))
    os.environ["DELEGATE_JOB"] = a.job
    signal.signal(signal.SIGTERM, stop_engine)
    background.write(root, a.job, status="running", pid=os.getpid())
    code = 1
    try:
        code = main(without(raw, "--job", True), unit_id)
    finally:
        entries = [e["id"] for e in ledger.entries(root) if e.get("job") == a.job]
        background.write(root, a.job, status="done", exit=code, finished=background.now(), entries=entries)
    return code


def job_command(a, raw: list[str]) -> int:
    root = scoping.repo_root(os.path.abspath(a.cwd))
    if a.submit:
        argv = without(raw, "--submit")
        job = background.submit(
            root,
            os.path.abspath(__file__),
            argv,
            os.path.abspath(a.cwd),
            label=("batch" if a.batch else os.path.basename(a.unit) if a.unit else a.tier),
        )
        print(
            f"job {job} started; wait in a background shell: python3 {os.path.abspath(__file__)} "
            f"--cwd {root} --wait {job}"
        )
        return 0
    if a.retry:
        state = background.read(root, a.retry)
        job = background.submit(root, os.path.abspath(__file__), state["argv"], state["cwd"], label=state.get("label"))
        print(f"job {job} started again from {a.retry}")
        return 0
    if a.jobs:
        print(background.table(background.jobs(root)))
        return 0
    if a.cancel:
        state = background.cancel(root, a.cancel)
        print(f"job {a.cancel}: {state['status']}")
        return 0
    job = a.wait or a.collect
    state = background.wait(root, job) if a.wait else background.read(root, job)
    out = background.output(root, job)
    print(f"job {job}: {state['status']}" + (f", exit {state['exit']}" if state.get("exit") is not None else ""))
    print(out.rstrip())
    if state["status"] == "running":
        return 0
    return state.get("exit") or (0 if state["status"] == "done" else 1)


def validate_cwd(cwd: str, home: str | None = None) -> None:
    """Refuse working in / or $HOME, where a broad sandbox has its widest blast radius."""
    resolved = os.path.realpath(cwd)
    home_real = os.path.realpath(home or os.path.expanduser("~"))
    if resolved == os.sep:
        raise ValueError(f"--cwd must not be {os.sep}; choose a repository worktree")
    if resolved == home_real:
        raise ValueError(f"--cwd must not be $HOME ({home_real}); choose a repository worktree")


def main(argv=None, unit_id: str | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("tier", nargs="?", choices=TIER_NAMES)
    p.add_argument("--prompt-file", help="the handoff prompt")
    p.add_argument("--cwd", default=os.getcwd(), help="the worktree the engine works in")
    p.add_argument("--read-only", action="store_true", help="no edits: diagnosis, research, review")
    p.add_argument(
        "--explore",
        action="store_true",
        help="read-only exploration that answers with a fixed, short report (templates/explore.md)",
    )
    p.add_argument(
        "--continue",
        dest="continue_from",
        metavar="ID",
        help="continue the engine session of a ledger entry (e.g. implement after --explore)",
    )
    p.add_argument(
        "--engine", choices=engines.ENGINES, help="who implements: opencode (default), codex, claude, or agy"
    )
    p.add_argument("--allow-paid", action="store_true", help="allow metered (per-token) or non-free OpenCode models")
    p.add_argument(
        "--no-sandbox",
        action="store_true",
        help="opencode, agy: skip bubblewrap; the scope is then only checked after the run",
    )
    p.add_argument(
        "--allow-domain",
        action="append",
        default=[],
        metavar="HOST",
        help="claude: let sandboxed commands reach HOST (repeatable); none by default",
    )
    p.add_argument(
        "--permission-mode",
        default="auto",
        choices=sorted(engines.WRITE_MODES),
        help="claude: permission mode when unscoped (auto, acceptEdits, dontAsk)",
    )
    p.add_argument("--max-budget-usd", type=float, help="claude: stop the run past this spend")
    p.add_argument("--allow-nested", action="store_true", help="allow delegation inside an already-delegated run")
    p.add_argument(
        "--allow-gh",
        action="store_true",
        help="pass the host GitHub token to the engine as GH_TOKEN (opt-in; off by default)",
    )
    p.add_argument("--show-models", action="store_true", help="opencode: list the free models of the account")
    p.add_argument("--validate-scopes", action="store_true", help="validate .agent-scopes.toml and exit")
    p.add_argument("--json", action="store_true", help="print the ledger entry and the result as JSON")
    p.add_argument("--scope", metavar="NAME", help="a named scope from .agent-scopes.toml")
    p.add_argument("--write", action="append", default=[], metavar="PATH", help="a path the unit may write (repeatable)")
    p.add_argument(
        "--read",
        action="append",
        default=[],
        metavar="PATH",
        help="a path the unit may read besides its write paths (repeatable)",
    )
    p.add_argument("--no-read-block", action="store_true", help="with a scope, let the unit read the whole repository")
    p.add_argument("--check", metavar="CMD", help="the unit's check, offered as run_check (codex/claude) and run after")
    p.add_argument(
        "--max-attempts",
        type=int,
        default=3,
        metavar="N",
        help="with a check: rounds in the same engine session, the first run included (default 3)",
    )
    p.add_argument(
        "--timeout",
        type=int,
        default=1800,
        metavar="SECS",
        help="stop an engine round after this long, resume it once to finish (default 1800; 0: none)",
    )
    p.add_argument(
        "--max-retries",
        type=int,
        default=2,
        metavar="N",
        help="retries of a transient engine error (rate limit, network) before a fallback model (default 2)",
    )
    p.add_argument(
        "--max-wait",
        type=int,
        default=300,
        metavar="SECS",
        help="longest wait before a retry; a longer retry-after goes to the fallback model (default 300)",
    )
    p.add_argument(
        "--commit",
        metavar="SUBJECT",
        help="when the unit passes, commit its changes and ledger line on the current (unit) branch",
    )
    p.add_argument("--commit-body", metavar="TEXT", help="with --commit: optional message body")
    p.add_argument(
        "--co-author",
        metavar="AUTHOR",
        help="with --commit: canonical 'Name <email>' for Co-Authored-By trailer",
    )
    p.add_argument(
        "--fixes",
        action="append",
        default=[],
        metavar="ID",
        help="this unit fixes the work of that delegation: a Fixes-Delegation trailer (repeatable)",
    )
    p.add_argument(
        "--orchestrator",
        default=os.environ.get("DELEGATE_ORCHESTRATOR"),
        help="who planned the unit, for the AI-Orchestrator trailer (else $DELEGATE_ORCHESTRATOR)",
    )
    p.add_argument(
        "--trailers",
        dest="trailers_of",
        metavar="ID",
        help="print the commit trailers of a ledger entry, for a commit made by hand",
    )
    p.add_argument(
        "--review",
        choices=["auto", "always", "never"],
        default="auto",
        help="independent unit review in a fresh read-only session: auto for hard units (default), always, never",
    )
    p.add_argument("--unit", metavar="FILE", help="run a unit contract (TOML; templates/unit.toml)")
    p.add_argument(
        "--batch",
        nargs="+",
        metavar="PATH",
        help="run unit contracts (files, or directories of *.toml) in the order their depends_on gives",
    )
    p.add_argument(
        "--parallel",
        type=int,
        default=1,
        metavar="N",
        help="with --batch: units at once, never two in one tree or with overlapping writes (default 1)",
    )
    p.add_argument(
        "--submit",
        action="store_true",
        help="run in the background and print the job id at once (then --wait, --collect, --cancel)",
    )
    p.add_argument("--jobs", action="store_true", help="list the background jobs of this repository")
    p.add_argument("--wait", metavar="JOB", help="block until the job ends, then print its result")
    p.add_argument("--collect", metavar="JOB", help="print the job's result so far, without waiting")
    p.add_argument("--cancel", metavar="JOB", help="stop the job and its engine round")
    p.add_argument("--retry", metavar="JOB", help="submit the job's command again")
    p.add_argument("--job", help=argparse.SUPPRESS)
    p.add_argument("--full", action="store_true", help="print the engine's whole final message, not its first lines")
    p.add_argument("--no-ledger", action="store_true", help="do not record the run in .agent-delegate/")
    p.add_argument("--no-handoff", action="store_true", help="record the run but not the handoff text")
    p.add_argument("--replay", metavar="ID", help="run a ledger entry's handoff again at its base commit")
    p.add_argument("--setup", metavar="CMD", help="with --replay: prepare the fresh worktree first (e.g. npm ci)")
    p.add_argument("--model", help="override the tier's model")
    p.add_argument("--effort", choices=sorted(engines.EFFORTS), help="override the tier's effort")
    p.add_argument("--tiers", help="JSON file overriding the tier table (ignores the routing file)")
    p.add_argument("--plan", help="the routing profile to use (else $DELEGATE_PLAN, else the file's active)")
    p.add_argument("--dry-run", action="store_true", help="print the command, run nothing")
    p.add_argument("--show-tiers", action="store_true", help="print the tier table in effect")
    p.add_argument("--next", metavar="TIER", choices=engines.ORDER, help="print the tier above TIER")
    a = p.parse_args(argv)
    a.unit_id = unit_id
    raw = list(argv if argv is not None else sys.argv[1:])

    try:
        validate_cwd(a.cwd)
    except ValueError as e:
        print(f"{NAME}: {e}", file=sys.stderr)
        return 2

    if a.validate_scopes:
        errors = scoping.validate_scopes(os.path.abspath(a.cwd))
        for error in errors:
            print(error, file=sys.stderr)
        return 2 if errors else 0

    if a.co_author is not None and not CO_AUTHOR_RE.match(a.co_author.strip()):
        print(f"{NAME}: --co-author must be 'Name <email@domain>', got {a.co_author!r}", file=sys.stderr)
        return 2
    if a.co_author is not None:
        a.co_author = a.co_author.strip()

    if a.job:
        return run_as_job(a, raw, unit_id)
    if a.submit or a.jobs or a.wait or a.collect or a.cancel or a.retry:
        if a.submit and current_depth() >= 1 and not a.allow_nested:
            print(f"{NAME}: refusing nested delegation (DELEGATE_DEPTH={current_depth()}); pass --allow-nested to override", file=sys.stderr)
            return 2
        try:
            return job_command(a, raw)
        except ValueError as e:
            print(f"{NAME}: {e}", file=sys.stderr)
            return 2
    if a.batch:
        if current_depth() >= 1 and not a.allow_nested:
            print(f"{NAME}: refusing nested delegation (DELEGATE_DEPTH={current_depth()}); pass --allow-nested to override", file=sys.stderr)
            return 2
        try:
            return run_batch(a, raw)
        except (ValueError, OSError, tomllib.TOMLDecodeError) as e:
            print(f"{NAME}: {e}", file=sys.stderr)
            return 2
    if a.unit:
        try:
            rest = list(argv if argv is not None else sys.argv[1:])
            i = rest.index("--unit")
            return run_unit(a.unit, rest[:i] + rest[i + 2 :])
        except (ValueError, OSError, tomllib.TOMLDecodeError) as e:
            print(f"{NAME}: {e}", file=sys.stderr)
            return 2

    try:
        if a.explore:
            a.read_only = True
        if a.continue_from and not a.replay:
            continued = continued_entry(a)
            a.tier = a.tier or continued["tier"]
            a.engine = continued["harness"]
            a.model = a.model or continued["model"]
        routing = None
        a.plan_name = None
        a.review_spec = None
        if not a.tiers and not a.replay and os.path.isfile(routing_path()):
            a.plan_name, routing = load_routing(routing_path(), a.plan)
        elif a.plan:
            raise ValueError(f"--plan needs a routing file ({routing_path()})")
        if a.explore and not a.tier:
            a.tier = "explore" if routing and "explore" in routing else "easy"
        if routing and not a.show_tiers:
            tier = a.tier or "easy"
            if tier not in routing:
                raise ValueError(f"profile {a.plan_name} has no tier {tier}")
            if a.engine and a.engine != routing[tier]["engine"]:
                raise ValueError(f"profile {a.plan_name} runs tier {tier} on {routing[tier]['engine']}, not {a.engine}")
            a.engine = routing[tier]["engine"]
            if "review" in routing:
                if routing["review"]["engine"] != a.engine:
                    raise ValueError(f"profile {a.plan_name}: the review tier must run on {a.engine}, like tier {tier}")
                a.review_spec = routing["review"]
        if not a.replay:
            a.engine = a.engine or default_engine()
        tiers = routing or (load_tiers(tiers_path(a.tiers), a.engine) if a.engine else None)
        if a.tier == "explore" and not routing:
            raise ValueError("tier explore needs a routing profile; use easy, medium or hard")
    except (ValueError, json.JSONDecodeError) as e:
        print(f"{NAME}: {e}", file=sys.stderr)
        return 2

    if a.trailers_of:
        try:
            root = scoping.repo_root(os.path.abspath(a.cwd))
        except ValueError:
            root = None
        entry = ledger.find(root, a.trailers_of) if root else None
        if not entry:
            print(f"{NAME}: no ledger entry {a.trailers_of}", file=sys.stderr)
            return 2
        print("\n".join(f"{k}: {v}" for k, v in trailers(entry, a.orchestrator, a.co_author)))
        return 0
    if a.show_models:
        print("\n".join(engines.free_models(os.environ.get("OPENCODE_BIN") or "opencode")))
        return 0
    if a.show_tiers:
        print(json.dumps({"plan": a.plan_name, "tiers": tiers} if routing else tiers, indent=2))
        return 0
    if a.next:
        up = escalate(a.next)
        print(up or "none")
        return 0 if up else 1

    if current_depth() >= 1 and not a.allow_nested:
        print(
            f"{NAME}: refusing nested delegation (DELEGATE_DEPTH={current_depth()}); pass --allow-nested to override",
            file=sys.stderr,
        )
        return 2

    cwd = os.path.abspath(a.cwd)
    try:
        root = scoping.repo_root(cwd)
    except ValueError:
        root = None
    try:
        if a.replay:
            if not root:
                raise ValueError("--replay needs a git repository")
            return replay(a, root)
        if not a.tier or not a.prompt_file:
            p.error("tier and --prompt-file are required")
        prompt_file = os.path.abspath(a.prompt_file)
        if not os.path.isfile(prompt_file):
            print(f"{NAME}: no prompt file {prompt_file}", file=sys.stderr)
            return 2
        with open(prompt_file, encoding="utf-8") as fh:
            prompt = fh.read()
        if not root and (a.scope or a.write or a.read):
            raise ValueError("a scope needs a git repository")
        unit_scope = scoping.resolve_scope(root, a.scope, a.write, a.read) if root else scoping.Scope()
        check = a.check or unit_scope.check
        session = continued["result"]["session_id"] if a.continue_from else None
        return execute(a, tier_spec(tiers, a), prompt, cwd, root, unit_scope or None, check, session=session)
    except ValueError as e:
        print(f"{NAME}: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
