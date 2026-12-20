#!/usr/bin/env python3
"""Print the sqlite_schema rows of an agy conversation db, to re-pin AGY_DB_SCHEMA in engines.py after an agy update.

Usage: python3 skills/delegate/scripts/agy_schema.py [<conversation.db>]

Without an argument it reads the newest db in ~/.gemini/antigravity-cli/conversations/. The db (and its WAL) is
copied to a private temp dir and opened there read-only, so the host file is never opened by SQLite. Run it on a
conversation the installed agy wrote unsandboxed or interactively, check that the rows hold no trigger, view or
virtual table, then paste the output over AGY_DB_SCHEMA and set AGY_DB_SCHEMA_VERSION to `agy --version`.
"""
from __future__ import annotations

import glob
import os
import shutil
import sqlite3
import sys
import tempfile


def schema_rows(db: str) -> list[tuple]:
    tmp = tempfile.mkdtemp(prefix="agy-schema-")
    try:
        copy = os.path.join(tmp, "conversation.db")
        shutil.copyfile(db, copy)
        if os.path.isfile(db + "-wal"):
            shutil.copyfile(db + "-wal", copy + "-wal")
        con = sqlite3.connect(f"file:{copy}?mode=ro", uri=True)
        try:
            con.execute("PRAGMA trusted_schema=OFF")
            return sorted(tuple(r) for r in con.execute("SELECT type, name, tbl_name, sql FROM sqlite_schema"))
        finally:
            con.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv: list[str]) -> int:
    if argv:
        db = argv[0]
    else:
        found = glob.glob(os.path.expanduser("~/.gemini/antigravity-cli/conversations/*.db"))
        if not found:
            print("agy_schema: no conversation db found; pass one", file=sys.stderr)
            return 2
        db = max(found, key=os.path.getmtime)
    rows = schema_rows(db)
    runs = [r for r in rows if r[0] in ("trigger", "view") or (r[3] or "").lstrip().upper().startswith("CREATE VIRTUAL")]
    if runs:
        print(f"agy_schema: {db} holds executable SQL, do not pin it: {runs}", file=sys.stderr)
        return 1
    print(f"# from {db}")
    print("AGY_DB_SCHEMA = frozenset(")
    print("    {")
    for row in rows:
        print(f"        {row!r},")
    print("    }")
    print(")")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
