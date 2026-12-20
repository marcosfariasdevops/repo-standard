#!/usr/bin/env python3
"""Print the sqlite_schema rows of an agy conversation db, to re-pin AGY_DB_SCHEMA in engines.py after an agy update.

Usage: python3 skills/delegate/scripts/agy_schema.py <conversation.db>

Pass a db the installed agy wrote in an unsandboxed or interactive session you started yourself: the path is
required, so no newest-file guess (which a run could forge with utime) picks one. The db and its WAL are opened
with O_NOFOLLOW, must be regular files, and are copied to a private temp dir; only the copy is opened, with the
same defensive connection delegate uses, and only sqlite_schema is read: no pragma, no table, no module.

It prints the raw rows as an AGY_DB_SCHEMA literal and, on stderr, the rows added (+) and removed (-) against the
pinned set. It exits 1 when any row is not a plain table or index by SQLite's own columns (a trigger, a view, a
virtual table, or SQL that does not start with SQLite's canonical CREATE TABLE / CREATE INDEX). It cannot tell
whether a plain CREATE TABLE or CREATE INDEX holds SQL SQLite runs (CHECK, DEFAULT expression, generated column,
expression or partial index): a human must read every added row before pinning it, then set
AGY_DB_SCHEMA_VERSION by hand to `agy --version`.
"""
from __future__ import annotations

import os
import shutil
import stat
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import engines  # noqa: E402


def _copy_regular(path: str, dest: str, missing_ok: bool = False) -> bool:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        if missing_ok:
            return False
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path} is not a regular file")
        with os.fdopen(os.dup(fd), "rb") as src, open(dest, "xb") as out:
            shutil.copyfileobj(src, out)
    finally:
        os.close(fd)
    return True


def read_rows(db: str) -> list[tuple]:
    """The (type, name, tbl_name, sql, rootpage) rows of `db`'s sqlite_schema, read from a private copy."""
    tmp = tempfile.mkdtemp(prefix="agy-schema-")
    try:
        copy = os.path.join(tmp, "conversation.db")
        _copy_regular(db, copy)
        _copy_regular(db + "-wal", copy + "-wal", missing_ok=True)
        con = engines._agy_connect(copy)
        try:
            return sorted(tuple(r) for r in con.execute("SELECT type, name, tbl_name, sql, rootpage FROM sqlite_schema"))
        finally:
            con.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def schema_rows(db: str) -> list[tuple]:
    return [row[:4] for row in read_rows(db)]


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__.strip().splitlines()[2], file=sys.stderr)
        return 2
    db = argv[0]
    try:
        full = read_rows(db)
    except (OSError, engines.AgyStateError, engines.sqlite3.Error) as error:
        print(f"agy_schema: cannot read {db}: {error}", file=sys.stderr)
        return 1
    rows = [row[:4] for row in full]
    for sign, diff in (("+", set(rows) - engines.AGY_DB_SCHEMA), ("-", engines.AGY_DB_SCHEMA - set(rows))):
        for row in sorted(diff, key=lambda r: (str(r[0]), str(r[1]))):
            print(f"{sign} {row!r}", file=sys.stderr)
    bad = engines._agy_schema_problems(full)
    if bad:
        print(
            f"agy_schema: {db} has rows that are not plain tables or indexes (trigger, view, virtual table or "
            f"non-canonical SQL), do not pin it: {', '.join(bad)}",
            file=sys.stderr,
        )
        return 1
    print(f"# from {db}")
    print("AGY_DB_SCHEMA = frozenset(")
    print("    {")
    for row in rows:
        print(f"        {row!r},")
    print("    }")
    print(")")
    print(
        "agy_schema: a human must review the SQL of every + row above before pinning it: a CHECK, a DEFAULT "
        "expression, a generated column, or an expression or partial index runs SQL inside host agy",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
