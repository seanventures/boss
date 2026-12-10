"""Every statement of db/schema.sql is whole (static, no database; BOSSAPP-1642, 2026-12-10).

Merges that stack two branches' additions at the same place can drop a shared line: a missing
`);` glued `CREATE TABLE standin_gateways` to the next branch's `CREATE TABLE model_breakers`, and
ensure_schema skipped the glued statement as one failure, so a fresh install had neither table.
test_schema_applies_clean catches that on a database; this catches it in a second, anywhere:

  * each statement opens and closes its parentheses;
  * each statement is ONE command: none starts a second top-level command (CREATE, ALTER,
    INSERT, COMMENT, GRANT, REVOKE, DROP, DO) on a line of its own at depth 0.

Literals and comments are stripped in ONE pass first, so a `'--'` in a string never cuts a line
and a `/* */` comment never hides one."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

_TOKEN = re.compile(r"""
    (?P<dollar>\$(?P<tag>[A-Za-z_]*)\$.*?\$(?P=tag)\$)   # $tag$ ... $tag$
  | (?P<string>'(?:[^']|'')*')                            # 'it''s'
  | (?P<ident>"(?:[^"]|"")*")                             # "quoted identifier"
  | (?P<line>--[^\n]*)                                    # -- comment
  | (?P<block>/\*.*?\*/)                                  # /* comment */
""", re.S | re.X)

#: Words that begin a statement of their own: one at the start of a line, at depth 0, after the
#: first command is a second statement glued on.
_COMMANDS = ("CREATE", "ALTER", "INSERT", "COMMENT", "GRANT", "REVOKE", "DROP", "DO")
#: …unless it is a clause of the command it is in (ALTER TABLE x / ALTER COLUMN y, an upsert's
#: DO UPDATE / DO NOTHING, ALTER TABLE x / DROP CONSTRAINT y).
_CLAUSES = {"ALTER": ("COLUMN", "CONSTRAINT"),
            "DROP": ("COLUMN", "CONSTRAINT", "DEFAULT", "NOT", "IDENTITY", "EXPRESSION"),
            "DO": ("UPDATE", "NOTHING")}


def code_of(stmt: str) -> str:
    """The statement with every literal and comment replaced in one left-to-right pass (strings
    and quoted identifiers by '' / "", comments by a space), line breaks kept."""
    def repl(m: re.Match) -> str:
        if m.group("line") or m.group("block"):
            return " " + "\n" * m.group(0).count("\n")
        if m.group("ident"):
            return '""'
        return "''"
    return _TOKEN.sub(repl, stmt)


def balanced(code: str) -> bool:
    depth = 0
    for ch in code:
        depth += ch == "("
        depth -= ch == ")"
        if depth < 0:
            return False
    return depth == 0


def commands(code: str) -> list[str]:
    """Top-level commands that start a line at paren depth 0 (the first command included)."""
    found, depth, at_line_start = [], 0, True
    i = 0
    while i < len(code):
        ch = code[i]
        if ch == "\n":
            at_line_start = True
        elif ch in " \t\r":
            pass
        else:
            if at_line_start and depth == 0:
                word = re.match(r"([A-Za-z]+)\s+([A-Za-z]+)?", code[i:])
                head = word.group(1).upper() if word else ""
                after = (word.group(2) or "").upper() if word else ""
                if head in _COMMANDS and after not in _CLAUSES.get(head, ()):
                    found.append(head)
            at_line_start = False
            depth += ch == "("
            depth -= ch == ")"
        i += 1
    return found


def _statements() -> list[str]:
    from boss_engine.db import split_statements

    return split_statements((ROOT / "db" / "schema.sql").read_text(encoding="utf-8"))


def test_every_statement_closes_its_parentheses():
    bad = [" ".join(s.split())[:140] for s in _statements() if not balanced(code_of(s))]
    assert not bad, f"statements with unbalanced parentheses (a dropped line?): {bad[:5]}"


def test_every_statement_is_one_command():
    bad = [" ".join(s.split())[:140] for s in _statements() if len(commands(code_of(s))) > 1]
    assert not bad, f"statements glued together: {bad[:5]}"


# ── the guard's own cases ──────────────────────────────────────────────────────────────────────

def test_the_guard_sees_a_create_glued_onto_an_alter_or_an_insert():
    glued_alter = "CREATE TABLE a (\n  id int\n);\nALTER TABLE a ADD COLUMN b int"
    assert len(commands(code_of(glued_alter))) == 2
    dropped = "CREATE TABLE a (\n  id int\nINSERT INTO b VALUES (1)"
    assert not balanced(code_of(dropped)) or len(commands(code_of(dropped))) == 2


def test_a_double_dash_in_a_string_or_a_block_comment_never_hides_a_line():
    in_string = "INSERT INTO t VALUES ('a -- not a comment (')\n"
    assert balanced(code_of(in_string)) and commands(code_of(in_string)) == ["INSERT"]
    block = "CREATE TABLE a (id int) /* (\nCREATE TABLE b ( */"
    assert balanced(code_of(block)) and commands(code_of(block)) == ["CREATE"]
    dollar = "DO $$ BEGIN\n  CREATE TABLE x (id int);\nEND $$"
    assert balanced(code_of(dollar)) and commands(code_of(dollar)) == ["DO"]


def test_one_command_with_its_own_keywords_is_one():
    upsert = ("INSERT INTO t (a) VALUES (1)\nON CONFLICT (a)\nDO UPDATE SET a = 2")
    assert commands(code_of(upsert)) == ["INSERT"]
    multi = "ALTER TABLE e\n  ALTER COLUMN c SET DEFAULT 1,\n  DROP CONSTRAINT k"
    assert commands(code_of(multi)) == ["ALTER"]
    trigger = "CREATE TRIGGER t BEFORE UPDATE ON x\nFOR EACH ROW EXECUTE FUNCTION f()"
    assert commands(code_of(trigger)) == ["CREATE"]
