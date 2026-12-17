#!/usr/bin/env python3
"""Delegated runs in the background, tracked in files: no daemon, no model call to ask how one is doing.

A job is one detached delegate.py process. Its state is .agent-delegate/runs/jobs/<job>/state.json
(gitignored) and its compact output is out.log beside it.
"""
from __future__ import annotations

import datetime
import json
import os
import secrets
import signal
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ledger  # noqa: E402

DONE = {"done", "cancelled", "lost"}


def job_dir(root: str, job: str) -> str:
    return os.path.join(root, ledger.DIR, "runs", "jobs", job)


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            return fh.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return True


def read(root: str, job: str) -> dict:
    path = os.path.join(job_dir(root, job), "state.json")
    if not os.path.isfile(path):
        raise ValueError(f"no job {job}")
    with open(path, encoding="utf-8") as fh:
        state = json.load(fh)
    # why: no pid yet means the job is still starting, not gone
    if state["status"] == "running" and state.get("pid") and not alive(state["pid"]):
        state["status"] = "lost"
    return state


def write(root: str, name: str, **fields) -> dict:
    path = os.path.join(job_dir(root, name), "state.json")
    state = {}
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
    state.setdefault("job", name)
    state.update(fields)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, sort_keys=True)
    os.replace(tmp, path)
    return state


def submit(root: str, script: str, argv: list[str], cwd: str, label: str | None = None) -> str:
    """Start argv as a detached delegate.py run; return the job id at once."""
    ledger.ignore_runs(root)
    job = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + secrets.token_hex(2)
    write(
        root,
        job,
        job=job,
        pid=None,
        argv=argv,
        cwd=cwd,
        label=label,
        status="running",
        started=now(),
        finished=None,
        exit=None,
    )
    with open(os.path.join(job_dir(root, job), "out.log"), "w", encoding="utf-8") as log:
        subprocess.Popen(
            [sys.executable, script, *argv, "--job", job],
            cwd=cwd,
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    return job


def jobs(root: str) -> list[dict]:
    base = os.path.join(root, ledger.DIR, "runs", "jobs")
    found = sorted(os.listdir(base)) if os.path.isdir(base) else []
    return [read(root, j) for j in found if os.path.isfile(os.path.join(base, j, "state.json"))]


def output(root: str, job: str) -> str:
    path = os.path.join(job_dir(root, job), "out.log")
    if not os.path.isfile(path):
        return ""
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read()


def wait(root: str, job: str, poll: float = 2.0, timeout: float | None = None) -> dict:
    """Block until the job ends; an orchestrator runs this in a background shell."""
    started = time.monotonic()
    while True:
        state = read(root, job)
        if state["status"] in DONE:
            return state
        if timeout is not None and time.monotonic() - started > timeout:
            return state
        time.sleep(poll)


def cancel(root: str, job: str, grace: float = 5.0) -> dict:
    """Stop the job and the engine round it runs."""
    state = read(root, job)
    if state["status"] in DONE:
        return state
    end = time.monotonic() + 10
    while not state.get("pid") and time.monotonic() < end:
        time.sleep(0.1)
        state = read(root, job)
    if not state.get("pid"):
        return write(root, job, status="lost", finished=now())
    try:
        os.killpg(state["pid"], signal.SIGTERM)
        end = time.monotonic() + grace
        while time.monotonic() < end and alive(state["pid"]):
            time.sleep(0.1)
        if alive(state["pid"]):
            os.killpg(state["pid"], signal.SIGKILL)
    except ProcessLookupError:
        pass
    return write(root, job, status="cancelled", finished=now())


def table(states: list[dict]) -> str:
    cols = [("job", 20), ("status", 9), ("exit", 4), ("label", 24), ("started", 25), ("finished", 25)]
    out = ["  ".join(n.ljust(w) for n, w in cols)]
    for s in states:
        out.append("  ".join(str("-" if s.get(n) is None else s.get(n)).ljust(w) for n, w in cols))
    return "\n".join(out)
