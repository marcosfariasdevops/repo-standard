#!/usr/bin/env python3
"""Print the sqlite_schema rows of an agy conversation db, to re-pin AGY_DB_SCHEMA in engines.py after an agy update.

Usage: python3 skills/delegate/scripts/agy_schema.py <conversation.db>

Pass a db the installed agy wrote in an unsandboxed or interactive session you started yourself: the path is
required, so no newest-file guess (which a run could forge with utime) picks one. The db and its WAL are opened
with O_NOFOLLOW, must be regular files, and are copied to a private temp dir; only the copy is opened, with the
same defensive connection and checker delegate uses at copy-back. A db with any row SQLite would run (trigger,
view, virtual table, CHECK, generated column, DEFAULT expression, expression or partial index) is refused (exit 1).
Otherwise the rows are printed as an AGY_DB_SCHEMA literal, the diff against the pinned set goes to stderr, and
AGY_DB_SCHEMA_VERSION is set by hand to `agy --version`.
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


def read_schema(db: str) -> tuple[list[tuple], dict]:
    """The sqlite_schema rows of `db` and the ones holding SQL SQLite would run, read from a private copy."""
    tmp = tempfile.mkdtemp(prefix="agy-schema-")
    try:
        copy = os.path.join(tmp, "conversation.db")
        _copy_regular(db, copy)
        _copy_regular(db + "-wal", copy + "-wal", missing_ok=True)
        con = engines._agy_connect(copy)
        try:
            rows = sorted(engines._agy_schema(con))
            return rows, engines._agy_schema_hazards(con, rows)
        finally:
            con.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def schema_rows(db: str) -> list[tuple]:
    return read_schema(db)[0]


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__.strip().splitlines()[2], file=sys.stderr)
        return 2
    db = argv[0]
    try:
        rows, hazards = read_schema(db)
    except (OSError, engines.AgyStateError, engines.sqlite3.Error) as error:
        print(f"agy_schema: cannot read {db}: {error}", file=sys.stderr)
        return 1
    if hazards:
        names = ", ".join(f"{kind} {name} ({why})" for (kind, name), why in sorted(hazards.items()))
        print(f"agy_schema: {db} holds SQL SQLite would run, do not pin it: {names}", file=sys.stderr)
        return 1
    for sign, diff in (("+", set(rows) - engines.AGY_DB_SCHEMA), ("-", engines.AGY_DB_SCHEMA - set(rows))):
        for row in sorted(diff, key=lambda r: (r[0], r[1])):
            print(f"{sign} {row!r}", file=sys.stderr)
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
