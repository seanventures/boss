"""No SQL reads inside a column that run data encryption seals (BOSSAPP-1522 part 2, design §5).

Once a column is sealed, Postgres holds ciphertext: an in-SQL read of it (`output->>'x'`,
`input ? 'k'`, `body::text`, `payload || …`, a key of the sealed build files) silently matches
nothing, or merges plaintext back next to the ciphertext. So every SQL statement in engine/ and
apps/api/ (tests excluded) and db/schema.sql is scanned for in-SQL reads of each column that is
sealed or will be, and counted per file:

  * SEALED columns allow only the modules that own them (the migration reads the legacy keys);
  * columns NOT YET sealed are a RATCHET: the count per file may only go down. Each column's PR
    moves its readers to the plaintext `*_meta` sidecar or to Python, and empties its part here.

A failure names the file, the column and the count. If the statement is about ANOTHER table's
column with the same name, it is still counted: rename the alias or move the read, do not raise
the baseline. Transcripts (agent_turns.content) and the run brief are not sealed in this version
(operator decision 2026-11-29) and are not scanned.
"""
from __future__ import annotations

import ast
import functools
import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCES = (ROOT / "engine" / "boss_engine", ROOT / "apps" / "api" / "app", ROOT / "apps" / "worker")

_OPS = r"\s*(?:->>?|#>>?|\?\||\?&|\?(?!\w)|@>|\|\||::\s*text\b|-\s*'|-\s*ARRAY)"

#: (name, the table the statement must mention, the in-SQL read pattern).
COLUMNS = {
    "code_task_runs.finalize_ctx build files": (
        r"\bcode_task_runs\b", r"'(?:saved_workspace|pending_diff|inherited_design)'"),
    "workflow_step_runs.output/input": (
        r"\bworkflow_step_runs\b", r"\b(?:output|input)" + _OPS + r"|jsonb_set\(\s*(?:\w+\.)?(?:output|input)\b"),
    "workflow_runs.input/output/context": (
        r"\bworkflow_runs\b", r"\b(?:input|output|context)" + _OPS + r"|jsonb_set\(\s*(?:\w+\.)?(?:input|output|context)\b"),
    "trace_payloads.body": (r"\btrace_payloads\b", r"\bbody" + _OPS),
    "agent_conversation_turns.payload": (
        r"\bagent_conversation_turns\b", r"\bpayload" + _OPS + r"|jsonb_set\(\s*(?:\w+\.)?payload\b"),
    "agent_chat_turns.result": (r"\bagent_chat_turns\b", r"\bresult" + _OPS),
}

#: Sealed columns: only these files may read inside them in SQL (legacy rows, the migration).
SEALED_OWNERS = {
    # put strips the legacy keys, migrate_batch / pending_migration find legacy rows. (run_payload's
    # lean_finalize_ctx builds its SQL from WORKSPACE_KEYS at run time, for legacy rows.)
    "code_task_runs.finalize_ctx build files": {"engine/boss_engine/services/build_files.py": None},
    # The sweep moves a legacy hot body to the cold store; migrate_batch seals legacy hot rows.
    "trace_payloads.body": {"engine/boss_engine/services/trace_payloads.py": None},
}

#: Not yet sealed: in-SQL reads today, per file. Only ever lower these.
RATCHET: dict[str, dict[str, int]] = {
    'workflow_step_runs.output/input': {
        'db/schema.sql': 3,   # +1 main's migration block, visible since #412 closed its DO $$
        'engine/boss_engine/services/agent_acts.py': 5,
        'engine/boss_engine/services/approved_prd_design.py': 2,
        'engine/boss_engine/services/cleared_causes.py': 2,
        'engine/boss_engine/services/decisions.py': 1,
        'engine/boss_engine/services/deploy_repair.py': 3,
        'engine/boss_engine/services/deploy_truth.py': 3,
        'engine/boss_engine/services/failure_owner.py': 1,
        'engine/boss_engine/services/project_experience/add_project.py': 2,
        'engine/boss_engine/services/project_experience/cards.py': 1,
        'engine/boss_engine/services/project_experience/knowledge.py': 1,
        'engine/boss_engine/services/quality_bar.py': 4,
        'engine/boss_engine/services/self_fix.py': 3,
        'engine/boss_engine/services/start_project.py': 2,
        'engine/boss_engine/services/workflow_advancer.py': 3,
        'engine/boss_engine/services/workflow_capability_runner.py': 23,
        'engine/boss_engine/services/workflow_costs.py': 6,
        'engine/boss_engine/services/workflow_precheck.py': 2,
        'engine/boss_engine/services/workflows.py': 9,
        'engine/boss_engine/services/run_decisions.py': 3,   # seen since the scanner reads every SQL string (review of #404)
        'engine/boss_engine/tools/builtin.py': 2,   # seen since the scanner reads every SQL string (review of #404)
    },
    'workflow_runs.input/output/context': {
        'db/schema.sql': 3,   # +1 main's migration block, visible since #412 closed its DO $$
        'engine/boss_engine/services/build_failure.py': 1,
        'engine/boss_engine/services/decisions.py': 1,
        'engine/boss_engine/services/deploy_repair.py': 3,
        'engine/boss_engine/services/failure_owner.py': 1,
        'engine/boss_engine/services/incident_response.py': 1,
        'engine/boss_engine/services/knowledge/dq_incident_pipeline.py': 1,
        'engine/boss_engine/services/knowledge/dq_platform.py': 1,
        'engine/boss_engine/services/knowledge/learning_writeback.py': 1,
        'engine/boss_engine/services/knowledge/project_setup.py': 1,
        'engine/boss_engine/services/knowledge/view_context.py': 1,
        'engine/boss_engine/services/project_experience/cards.py': 1,
        'engine/boss_engine/services/project_experience/jump.py': 2,
        'engine/boss_engine/services/project_experience/knowledge.py': 2,
        'engine/boss_engine/services/project_experience/work.py': 7,
        'engine/boss_engine/services/quality_bar.py': 4,
        'engine/boss_engine/services/review_packet.py': 1,
        'engine/boss_engine/services/security_review_steps.py': 1,
        'engine/boss_engine/services/start_project.py': 1,
        'engine/boss_engine/services/ticket_intake.py': 1,
        'engine/boss_engine/services/ticket_sync.py': 5,
        'engine/boss_engine/services/workflow_advancer.py': 2,
        'engine/boss_engine/services/workflow_capability_runner.py': 11,
        'engine/boss_engine/services/workflow_costs.py': 6,
        'engine/boss_engine/services/workflow_test_runs.py': 1,
        'engine/boss_engine/services/workflows.py': 3,
        'engine/boss_engine/tools/builtin.py': 1,
        'engine/boss_engine/services/run_decisions.py': 3,   # seen since the scanner reads every SQL string (review of #404)
    },
    'agent_conversation_turns.payload': {
        'engine/boss_engine/services/agent_converse.py': 3,
        'engine/boss_engine/services/conversation_spend.py': 1,
    },
    'agent_chat_turns.result': {
    },
}


def _strings(node: ast.AST) -> str:
    parts: list[str] = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            parts.append(sub.value)
        elif isinstance(sub, ast.FormattedValue):
            parts.append(" ? ")
    return " ".join(parts)


#: Calls whose first argument is SQL, whatever a module imported them as.
_SQL_CALLS = {"text", "sql", "_sql", "_text", "_t", "sa_text", "sql_text", "exec_driver_sql", "execute"}
_LOOKS_SQL = re.compile(r"\b(?:SELECT|UPDATE|INSERT|DELETE)\b", re.I)


def _statements_py(path: Path) -> list[str]:
    """Every SQL text in a module: the first argument of any call to text()/sql()/_text()/… (and
    of `.execute(…)` / `exec_driver_sql(…)` with a literal), any alias `from sqlalchemy import
    text as X`, any name ending in `text`/`sql`, and any string held in ANY variable that reads
    like SQL — f-string parts included (a key written as `{k}` is still an in-SQL read)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    calls = set(_SQL_CALLS)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("sqlalchemy"):
            calls |= {a.asname for a in node.names if a.name == "text" and a.asname}
    out: list[str] = []
    seen: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            low = str(name).lower()
            if not node.args or id(node.args[0]) in seen:
                continue
            arg = node.args[0]
            if name in ("execute", "exec_driver_sql"):
                # Only a literal handed straight in: `execute(text(...))` is counted at text().
                if isinstance(arg, (ast.Constant, ast.JoinedStr, ast.BinOp)):
                    out.append(_strings(arg))
                    seen.add(id(arg))
            elif name in calls or low.endswith("text") or low.endswith("sql"):
                out.append(_strings(arg))
                seen.add(id(arg))
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, (
                ast.Constant, ast.JoinedStr, ast.BinOp)) and id(node.value) not in seen:
            held = _strings(node.value)
            if _LOOKS_SQL.search(held):
                out.append(held)
    return out


def _statements_schema() -> list[str]:
    return (ROOT / "db" / "schema.sql").read_text(encoding="utf-8").split(";")


@functools.lru_cache(maxsize=1)
def scan() -> dict[str, Counter]:
    found: dict[str, Counter] = {name: Counter() for name in COLUMNS}
    files = [(p, _statements_py(p)) for root in SOURCES for p in sorted(root.rglob("*.py"))
             if "tests" not in p.parts]
    files.append((ROOT / "db" / "schema.sql", _statements_schema()))
    for path, statements in files:
        rel = str(path.relative_to(ROOT))
        for stmt in statements:
            if not re.search(r"\b(?:SELECT|UPDATE|INSERT|DELETE|WHERE|CREATE|ALTER)\b", stmt, re.I):
                continue
            for name, (table, pattern) in COLUMNS.items():
                if re.search(table, stmt) and (hits := len(re.findall(pattern, stmt, re.I))):
                    found[name][rel] += hits
    return found


def test_a_sealed_column_is_read_in_sql_only_by_its_owner():
    found = scan()
    for name, owners in SEALED_OWNERS.items():
        extra = {f: n for f, n in found[name].items()
                 if f not in owners or (owners[f] is not None and n > owners[f])}
        assert not extra, (f"{name} is sealed at rest: these files read inside it in SQL, which "
                           f"matches ciphertext. Read it through services/build_files.py: {extra}")


def test_columns_not_yet_sealed_only_lose_in_sql_readers():
    found = scan()
    for name in COLUMNS:
        if name in SEALED_OWNERS:
            continue
        base = RATCHET.get(name, {})
        grew = {f: (n, base.get(f, 0)) for f, n in found[name].items() if n > base.get(f, 0)}
        assert not grew, (f"{name} will be sealed (design §5): new in-SQL reads of it. Read the "
                          f"plaintext *_meta sidecar, or the column whole and the key in Python. "
                          f"(file: (now, allowed)) {grew}")


def test_the_scanner_sees_reads_hidden_behind_another_name(tmp_path):
    src = tmp_path / "mod.py"
    src.write_text(
        "from sqlalchemy import text as T\n"
        "def a(c):\n"
        "    return c.execute(_text(\"SELECT output->>'x' FROM workflow_step_runs\"))\n"
        "def b(c):\n"
        "    return c.execute(T(\"SELECT s.input->'y' FROM workflow_step_runs s\"))\n"
        "def d(c, k):\n"
        "    q = f\"SELECT output->>'{k}' FROM workflow_step_runs WHERE id = :i\"\n"
        "    return c.execute(q)\n")
    stmts = _statements_py(src)
    table, pattern = COLUMNS["workflow_step_runs.output/input"]
    assert sum(len(re.findall(pattern, st, re.I)) for st in stmts if re.search(table, st)) == 3


def test_the_scanner_sees_an_in_sql_read():
    """The scanner itself: a known read is found, a plain whole-column read is not."""
    stmt = "SELECT s.output->>'code_task_run_id' FROM workflow_step_runs s WHERE s.id = :i"
    table, pattern = COLUMNS["workflow_step_runs.output/input"]
    assert re.search(table, stmt) and re.findall(pattern, stmt, re.I)
    plain = "SELECT output, input FROM workflow_step_runs WHERE id = :i"
    assert not re.findall(pattern, plain, re.I)
    build = "UPDATE code_task_runs SET finalize_ctx = finalize_ctx || jsonb_build_object('pending_diff', :d)"
    assert re.findall(COLUMNS["code_task_runs.finalize_ctx build files"][1], build)
