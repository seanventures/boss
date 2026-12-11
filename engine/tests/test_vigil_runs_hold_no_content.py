"""vigil_runs holds no content (BOSSAPP-1675; operator's rule, 2026-12-11).

Metric aggregates, findings, validation evidence, reports and root-cause notes are customer data
and NEVER go into Postgres: they are files on the Vigil store. The run index keeps ids, status,
counts (numbers only), the folder URI, checksum and expiry. This guard reads db/schema.sql (no
database): every column of vigil_runs, including any added later by ALTER TABLE, must be one of
the columns below with its type. A new text, jsonb, json, bytea or array column fails here until
somebody decides, in this file, why it cannot hold a finding.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = ROOT / "db" / "schema.sql"

#: column -> (type, why it cannot hold content)
ALLOWED: dict[str, tuple[str, str]] = {
    "run_id": ("TEXT", "an id"),
    "org_id": ("TEXT", "an id"),
    "project_id": ("TEXT", "an id"),
    "task_id": ("TEXT", "an id"),
    "period_start": ("TIMESTAMPTZ", "a time"),
    "period_end": ("TIMESTAMPTZ", "a time"),
    "version": ("INT", "a number"),
    "status": ("TEXT", "a CHECKed enum"),
    "store_uri": ("TEXT", "the folder's URI, built from checked id parts (vigil/store/base.py)"),
    "file_count": ("INT", "a number"),
    "bytes": ("BIGINT", "a number"),
    "checksum": ("TEXT", "a sha256, CHECKed to 64 hex characters"),
    "created_at": ("TIMESTAMPTZ", "a time"),
    "expires_at": ("TIMESTAMPTZ", "a time"),
    "deleted_at": ("TIMESTAMPTZ", "a time"),
    "legal_hold": ("BOOLEAN", "a flag"),
    "restricted": ("BOOLEAN", "a flag: the scope includes a restricted region group"),
    "counts": ("JSONB", "numbers only: CHECK jsonb_path_exists(counts, '$.* ? (@.type() != \"number\")') is false"),
}
CONTENT_TYPES = ("TEXT", "VARCHAR", "CHAR", "JSON", "JSONB", "BYTEA", "XML", "[]", "CITEXT")


def _create_body() -> str:
    sql = SCHEMA.read_text()
    m = re.search(r"CREATE TABLE IF NOT EXISTS vigil_runs \((.*?)\n\);", sql, re.S)
    assert m, "vigil_runs is no longer created in db/schema.sql"
    return m.group(1)


def _columns() -> dict[str, str]:
    cols: dict[str, str] = {}
    for line in _create_body().split("\n"):
        line = line.strip()
        m = re.match(r"^([a-z_]+)\s+([A-Z][A-Z]*(?:\s*\[\])?)", line)
        if m and m.group(1) not in ("check", "unique", "primary", "constraint", "foreign"):
            cols[m.group(1)] = m.group(2).replace(" ", "")
    for m in re.finditer(r"ALTER TABLE (?:IF EXISTS )?vigil_runs\s+ADD COLUMN (?:IF NOT EXISTS )?"
                         r"([a-z_]+)\s+([A-Za-z]+(?:\s*\[\])?)", SCHEMA.read_text(), re.I):
        cols[m.group(1)] = m.group(2).upper().replace(" ", "")
    return cols


def test_every_vigil_runs_column_is_declared_and_holds_no_content():
    cols = _columns()
    assert cols, "no columns parsed from vigil_runs"
    unknown = sorted(set(cols) - set(ALLOWED))
    assert not unknown, (
        f"vigil_runs gained column(s) {unknown}: findings, reports and metric data belong in files "
        "on the Vigil store, never in Postgres. An id, number or time may be added to ALLOWED here "
        "with the reason it cannot hold content.")
    for name, typ in cols.items():
        assert typ == ALLOWED[name][0], f"vigil_runs.{name} is {typ}, declared {ALLOWED[name][0]}"
    content = sorted(n for n, t in cols.items() if any(c in t for c in CONTENT_TYPES))
    assert content == ["checksum", "counts", "org_id", "project_id", "run_id", "status",
                       "store_uri", "task_id"], content


def test_counts_hold_numbers_only_and_the_checksum_is_a_hash():
    body = _create_body()
    assert "jsonb_path_exists(counts, '$.* ? (@.type() != \"number\")')" in body
    assert "checksum ~ '^[0-9a-f]{64}$'" in body
    assert "status IN ('running', 'complete', 'failed', 'deleted')" in body
