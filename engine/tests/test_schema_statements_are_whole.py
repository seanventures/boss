"""Every statement of db/schema.sql is whole (static, no database; BOSSAPP-1642, 2026-12-10).

Merges that stack two branches' additions at the same place can drop a shared line: a missing
`);` glued `CREATE TABLE standin_gateways` to the next branch's `CREATE TABLE model_breakers`, and
ensure_schema skipped the glued statement as one failure, so a fresh install had neither table.
test_schema_applies_clean catches that on a database; this catches it in a second, anywhere:
each statement opens and closes its parentheses, and no statement holds a second CREATE."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _statements() -> list[str]:
    from boss_engine.db import split_statements

    return split_statements((ROOT / "db" / "schema.sql").read_text(encoding="utf-8"))


def _code(stmt: str) -> str:
    """The statement without comments and string/dollar-quoted literals."""
    out = re.sub(r"\$([A-Za-z_]*)\$.*?\$\1\$", "''", stmt, flags=re.S)
    out = re.sub(r"--[^\n]*", "", out)
    return re.sub(r"'(?:[^']|'')*'", "''", out)


def test_every_statement_closes_its_parentheses():
    bad = []
    for stmt in _statements():
        code = _code(stmt)
        if code.count("(") != code.count(")"):
            bad.append(" ".join(stmt.split())[:140])
    assert not bad, f"statements with unbalanced parentheses (a dropped line?): {bad[:5]}"


def test_no_statement_holds_a_second_create():
    bad = []
    for stmt in _statements():
        code = _code(stmt).upper()
        if len(re.findall(r"\bCREATE\s+(?:UNIQUE\s+)?(?:TABLE|INDEX)\b", code)) > 1:
            bad.append(" ".join(stmt.split())[:140])
    assert not bad, f"statements glued together: {bad[:5]}"
