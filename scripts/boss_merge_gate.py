#!/usr/bin/env python3
"""Reproducible in-repo CI merge gate runner (`boss/merge-gate`, BOSSAPP-1547).

Runs the 5 canonical merge-gate checks deterministically from local dev,
self-hosted CI, or GitHub Actions:

  1. schema-x2  — Lexical + dollar-quote + idempotency lint of db/schema.sql,
                  and when a Postgres URL is provided (without --offline),
                  applies db/schema.sql twice in a row via psql to prove
                  idempotent execution.
  2. markers    — Scans tracked files (`git ls-files`) for leftover git
                  conflict markers without false positives on SQL comments or
                  Markdown setext headings.
  3. web-types  — Runs `tsc --noEmit` in apps/web (auto-detecting local
                  node_modules/.bin/tsc or `pnpm exec tsc`, with
                  `--web-node-modules` override for worktrees).
  4. py3.11     — Verifies Python >= 3.11, runs ruff real-bug checks
                  (E9,F63,F7,F82), `compileall`, `scripts/known_failures.py
                  check`, and `apps.api.tests.identity_matrix` (0 undeclared).
  5. p0-tier    — Runs `scripts/test-tier.sh <tier>` (default: P0).

Exits 0 ONLY when every selected check passes, 1 on any check failure, and 2
on invalid CLI arguments.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

GATE_NAME = "boss/merge-gate"
TICKET_ID = "BOSSAPP-1547"
ROOT = Path(__file__).resolve().parents[1]

ALL_CHECKS: tuple[str, ...] = (
    "schema-x2",
    "markers",
    "web-types",
    "py3.11",
    "p0-tier",
)

VALID_TIERS: tuple[str, ...] = ("P0", "P1", "P2", "major", "changed")
RUFF_SELECT = "E9,F63,F7,F82"
PYTHON_TARGETS: tuple[str, ...] = ("engine", "apps", "scripts")

_DOLLAR_TAG_RE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")
_CONFLICT_OPEN_RE = re.compile(rb"^<{7}(?: |$)")
_CONFLICT_CLOSE_RE = re.compile(rb"^>{7}(?: |$)")
_CONFLICT_MID_RE = re.compile(rb"^={7}$")
_CONFLICT_BASE_RE = re.compile(rb"^\|{7} ")
_DOC_SETEXT_EXTS = frozenset({".md", ".markdown", ".mdx", ".rst", ".txt"})
_PY_VERSION_RE = re.compile(r"Python\s+(\d+)\.(\d+)(?:\.(\d+))?")
_UNDECLARED_RE = re.compile(r"\b(\d+)\s+undeclared\b", re.IGNORECASE)


@dataclasses.dataclass(frozen=True)
class SubcheckResult:
    name: str
    status: str  # "PASS" | "FAIL"
    seconds: float
    detail: str
    command: tuple[str, ...] = ()
    returncode: int | None = None
    output_tail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class CheckResult:
    name: str
    label: str
    mode: str
    status: str  # "PASS" | "FAIL" | "SKIP"
    seconds: float
    detail: str
    subchecks: tuple[SubcheckResult, ...] = ()
    metadata: dict[str, Any] = dataclasses.field(default_factory=dict)
    output_tail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "mode": self.mode,
            "status": self.status,
            "seconds": round(self.seconds, 3),
            "detail": self.detail,
            "subchecks": [s.to_dict() for s in self.subchecks],
            "metadata": self.metadata,
            "output_tail": self.output_tail,
        }


@dataclasses.dataclass(frozen=True)
class GateConfig:
    repo_root: Path = ROOT
    selected_checks: tuple[str, ...] = ALL_CHECKS
    tier: str = "P0"
    since: str | None = None
    database_url: str | None = None
    offline: bool = False
    web_node_modules: Path | None = None
    python_bin: str = sys.executable
    psql_bin: str | None = None
    schema_path: Path | None = None
    min_python: tuple[int, int] = (3, 11)
    fail_fast: bool = False
    json_out: Path | None = None
    markdown_out: Path | None = None


CommandRunner = Callable[..., subprocess.CompletedProcess[str]]


def _default_run_cmd(
    cmd: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd),
        cwd=str(cwd),
        env=dict(env) if env is not None else None,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def redact_database_url(url: str) -> str:
    """Return a Postgres URL safe for logs and reports (password masked)."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return "<invalid-database-url>"
    if not parsed.scheme or not parsed.netloc:
        return "<database-url>"
    host = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    if parsed.username is not None:
        creds = f"{parsed.username}:***" if parsed.password is not None else parsed.username
        netloc = f"{creds}@{host}{port}"
    else:
        netloc = f"{host}{port}"
    return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


def normalize_psql_url(url: str) -> str:
    """Convert SQLAlchemy-style postgresql+psycopg:// URLs to libpq postgresql://."""
    if url.startswith("postgresql+"):
        idx = url.find("://")
        if idx != -1:
            return "postgresql" + url[idx:]
    if url.startswith("postgres+"):
        idx = url.find("://")
        if idx != -1:
            return "postgres" + url[idx:]
    return url


def derive_pg_server_url(url: str) -> str:
    """Return scheme://user:pass@host:port (no database path) for test-tier.sh."""
    libpq = normalize_psql_url(url)
    parsed = urllib.parse.urlsplit(libpq)
    if not parsed.scheme or not parsed.netloc:
        return libpq
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))


def _tail_lines(text: str, max_lines: int = 25, max_chars: int = 2400) -> str:
    cleaned = text.strip()
    if not cleaned:
        return ""
    lines = cleaned.splitlines()
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
    joined = "\n".join(lines)
    if len(joined) > max_chars:
        joined = joined[-max_chars:]
    return joined


def _combine_output(proc: subprocess.CompletedProcess[str]) -> str:
    parts = [p for p in (proc.stdout or "", proc.stderr or "") if p]
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Check 1: schema-x2
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class SchemaLintReport:
    ok: bool
    statements: int
    dollar_blocks: int
    do_blocks: int
    errors: tuple[str, ...]


def lint_schema_sql(sql_text: str) -> SchemaLintReport:
    """Lexical, dollar-quote, DO-block, and idempotency lint for PostgreSQL DDL.

    Catches:
      - Unclosed dollar-quoted blocks (`$$` or `$tag$`), including missing `END $$;`
      - `DO <tag>` blocks whose body lacks a terminating `END` or trailing `;`
      - Unclosed block comments (`/* ... */`), single-quoted strings, or double-quoted identifiers
      - Unbalanced top-level parentheses or trailing unterminated SQL statements
      - Top-level `CREATE [UNLOGGED|TEMP] TABLE` / `CREATE [UNIQUE] INDEX` missing `IF NOT EXISTS`
    """
    if not sql_text.strip():
        return SchemaLintReport(
            ok=False,
            statements=0,
            dollar_blocks=0,
            do_blocks=0,
            errors=("schema SQL is empty",),
        )

    i = 0
    n = len(sql_text)
    line = 1
    dollar_blocks = 0
    do_blocks = 0
    paren_depth = 0
    errors: list[str] = []
    cur_stmt_chars: list[str] = []
    cur_stmt_line = 1
    statements: list[tuple[int, str]] = []

    while i < n:
        ch = sql_text[i]
        if ch == "\n":
            line += 1
            cur_stmt_chars.append(ch)
            i += 1
            continue

        # Line comment: -- ... \n
        if ch == "-" and i + 1 < n and sql_text[i + 1] == "-":
            newline_pos = sql_text.find("\n", i)
            i = n if newline_pos == -1 else newline_pos
            continue

        # Nested block comment: /* ... */
        if ch == "/" and i + 1 < n and sql_text[i + 1] == "*":
            start_line = line
            depth = 1
            i += 2
            while i < n and depth > 0:
                if sql_text[i] == "\n":
                    line += 1
                    i += 1
                elif sql_text[i] == "/" and i + 1 < n and sql_text[i + 1] == "*":
                    depth += 1
                    i += 2
                elif sql_text[i] == "*" and i + 1 < n and sql_text[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            if depth != 0:
                errors.append(f"line {start_line}: unclosed block comment '/*'")
            cur_stmt_chars.append(" ")
            continue

        # Single-quoted string literal: '...' with '' escape
        if ch == "'":
            start_line = line
            i += 1
            closed = False
            while i < n:
                if sql_text[i] == "\n":
                    line += 1
                    i += 1
                elif sql_text[i] == "'":
                    if i + 1 < n and sql_text[i + 1] == "'":
                        i += 2
                    else:
                        i += 1
                        closed = True
                        break
                else:
                    i += 1
            if not closed:
                errors.append(f"line {start_line}: unclosed single-quoted string")
            cur_stmt_chars.append("''")
            continue

        # Double-quoted identifier: "..." with "" escape
        if ch == '"':
            start_line = line
            i += 1
            closed = False
            while i < n:
                if sql_text[i] == "\n":
                    line += 1
                    i += 1
                elif sql_text[i] == '"':
                    if i + 1 < n and sql_text[i + 1] == '"':
                        i += 2
                    else:
                        i += 1
                        closed = True
                        break
                else:
                    i += 1
            if not closed:
                errors.append(f"line {start_line}: unclosed double-quoted identifier")
            cur_stmt_chars.append('""')
            continue

        # Dollar-quoted string: $$...$$ or $tag$...$tag$
        if ch == "$":
            match = _DOLLAR_TAG_RE.match(sql_text, i)
            if match is not None:
                tag = match.group(0)
                start_line = line
                stmt_prefix = "".join(cur_stmt_chars).strip()
                is_do_block = bool(
                    re.search(r"(?i)(?:^|\s)DO(?:\s+LANGUAGE\s+[A-Za-z_][A-Za-z0-9_]*)?$", stmt_prefix)
                )
                i = match.end()
                end_pos = sql_text.find(tag, i)
                if end_pos == -1:
                    errors.append(
                        f"line {start_line}: unclosed dollar-quoted block {tag}"
                    )
                    cur_stmt_chars.clear()
                    break
                body = sql_text[i:end_pos]
                line += body.count("\n")
                i = end_pos + len(tag)
                dollar_blocks += 1
                if is_do_block:
                    do_blocks += 1
                    body_no_comments = re.sub(r"--[^\n]*", "", body)
                    body_no_comments = re.sub(r"/\*.*?\*/", "", body_no_comments, flags=re.DOTALL)
                    body_clean = body_no_comments.strip()
                    if not re.search(
                        r"(?i)\bEND(?:\s+[A-Za-z_][A-Za-z0-9_]*)?\s*;?$",
                        body_clean,
                    ):
                        errors.append(
                            f"line {start_line}: DO {tag} block body does not end with END before closing {tag}"
                        )
                    after = sql_text[i : i + 64].lstrip()
                    if not (
                        after.startswith(";")
                        or re.match(r"(?i)^LANGUAGE\b", after)
                    ):
                        errors.append(
                            f"line {line}: DO {tag} closing delimiter is not followed by ';' or LANGUAGE"
                        )
                cur_stmt_chars.append(f" {tag}...{tag} ")
                continue

        if ch == "(":
            paren_depth += 1
        elif ch == ")":
            paren_depth -= 1
            if paren_depth < 0:
                errors.append(f"line {line}: unmatched closing parenthesis ')'")
                paren_depth = 0

        if ch == ";" and paren_depth == 0:
            stmt_text = "".join(cur_stmt_chars).strip()
            if stmt_text:
                statements.append((cur_stmt_line, stmt_text))
            cur_stmt_chars = []
            cur_stmt_line = line
            i += 1
            continue

        if not cur_stmt_chars and not ch.isspace():
            cur_stmt_line = line
        cur_stmt_chars.append(ch)
        i += 1

    if paren_depth != 0:
        errors.append(f"unclosed '(' at EOF (remaining depth={paren_depth})")

    trailing = "".join(cur_stmt_chars).strip()
    if trailing and not errors:
        errors.append(
            f"line {cur_stmt_line}: trailing unterminated SQL statement: {trailing[:80]!r}"
        )

    # Idempotency lint on top-level DDL (outside dollar-quoted bodies).
    for stmt_line, stmt in statements:
        norm = re.sub(r"\s+", " ", stmt).strip()
        if re.match(r"(?i)^CREATE\s+(?:UNLOGGED\s+|TEMP(?:ORARY)?\s+)?TABLE\b", norm):
            if not re.match(
                r"(?i)^CREATE\s+(?:UNLOGGED\s+|TEMP(?:ORARY)?\s+)?TABLE\s+IF\s+NOT\s+EXISTS\b",
                norm,
            ):
                errors.append(
                    f"line {stmt_line}: top-level CREATE TABLE missing IF NOT EXISTS: {norm[:90]}"
                )
        elif re.match(r"(?i)^CREATE\s+(?:UNIQUE\s+)?INDEX\b", norm):
            if not re.match(
                r"(?i)^CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?IF\s+NOT\s+EXISTS\b",
                norm,
            ):
                errors.append(
                    f"line {stmt_line}: top-level CREATE INDEX missing IF NOT EXISTS: {norm[:90]}"
                )

    return SchemaLintReport(
        ok=len(errors) == 0,
        statements=len(statements),
        dollar_blocks=dollar_blocks,
        do_blocks=do_blocks,
        errors=tuple(errors),
    )


def run_schema_x2(
    config: GateConfig,
    *,
    run_cmd: CommandRunner = _default_run_cmd,
) -> CheckResult:
    t0 = time.monotonic()
    schema_path = config.schema_path or (config.repo_root / "db" / "schema.sql")
    if not schema_path.is_file():
        return CheckResult(
            name="schema-x2",
            label="schema-x2 (lexical)",
            mode="lexical",
            status="FAIL",
            seconds=time.monotonic() - t0,
            detail=f"schema file not found: {schema_path}",
            metadata={"schema_path": str(schema_path)},
        )

    sql_text = schema_path.read_text(encoding="utf-8")
    lint_t0 = time.monotonic()
    lint = lint_schema_sql(sql_text)
    lint_secs = time.monotonic() - lint_t0

    lexical_sub = SubcheckResult(
        name="lexical-lint",
        status="PASS" if lint.ok else "FAIL",
        seconds=lint_secs,
        detail=(
            f"{lint.statements} statements, {lint.dollar_blocks} dollar-quote blocks "
            f"({lint.do_blocks} DO blocks), 0 lint errors"
            if lint.ok
            else f"{len(lint.errors)} lint error(s): {lint.errors[0]}"
        ),
        output_tail="\n".join(lint.errors[:20]),
    )

    if not lint.ok:
        mode = "lexical" if (config.offline or not config.database_url) else "db x2"
        return CheckResult(
            name="schema-x2",
            label=f"schema-x2 ({mode})",
            mode=mode,
            status="FAIL",
            seconds=time.monotonic() - t0,
            detail=lexical_sub.detail,
            subchecks=(lexical_sub,),
            metadata={
                "schema_path": str(schema_path),
                "statements": lint.statements,
                "dollar_blocks": lint.dollar_blocks,
                "do_blocks": lint.do_blocks,
                "errors": list(lint.errors),
            },
            output_tail="\n".join(lint.errors[:20]),
        )

    if config.offline or not config.database_url:
        reason = "offline mode" if config.offline else "no DATABASE_URL"
        return CheckResult(
            name="schema-x2",
            label="schema-x2 (lexical)",
            mode="lexical",
            status="PASS",
            seconds=time.monotonic() - t0,
            detail=f"{lexical_sub.detail} ({reason})",
            subchecks=(lexical_sub,),
            metadata={
                "schema_path": str(schema_path),
                "statements": lint.statements,
                "dollar_blocks": lint.dollar_blocks,
                "do_blocks": lint.do_blocks,
                "db_applied": False,
                "offline": config.offline,
            },
        )

    # Live DB x2 apply mode
    psql_bin = config.psql_bin or shutil.which("psql")
    redacted_url = redact_database_url(config.database_url)
    if not psql_bin:
        return CheckResult(
            name="schema-x2",
            label="schema-x2 (db x2)",
            mode="db x2",
            status="FAIL",
            seconds=time.monotonic() - t0,
            detail="psql not found on PATH (pass --psql or --offline)",
            subchecks=(lexical_sub,),
            metadata={
                "schema_path": str(schema_path),
                "database_url": redacted_url,
                "db_applied": False,
            },
        )

    libpq_url = normalize_psql_url(config.database_url)
    subchecks: list[SubcheckResult] = [lexical_sub]
    pass_results: list[dict[str, Any]] = []

    for pass_num in (1, 2):
        cmd = (
            psql_bin,
            "-v",
            "ON_ERROR_STOP=1",
            "--no-psqlrc",
            "--quiet",
            "-f",
            str(schema_path),
            libpq_url,
        )
        redacted_cmd = (
            psql_bin,
            "-v",
            "ON_ERROR_STOP=1",
            "--no-psqlrc",
            "--quiet",
            "-f",
            str(schema_path),
            redacted_url,
        )
        pt0 = time.monotonic()
        try:
            proc = run_cmd(cmd, cwd=config.repo_root)
        except OSError as exc:
            p_secs = time.monotonic() - pt0
            sub = SubcheckResult(
                name=f"db-apply-{pass_num}",
                status="FAIL",
                seconds=p_secs,
                detail=f"pass {pass_num}/2 failed to launch psql: {exc}",
                command=redacted_cmd,
                output_tail=str(exc),
            )
            subchecks.append(sub)
            return CheckResult(
                name="schema-x2",
                label="schema-x2 (db x2)",
                mode="db x2",
                status="FAIL",
                seconds=time.monotonic() - t0,
                detail=sub.detail,
                subchecks=tuple(subchecks),
                metadata={
                    "schema_path": str(schema_path),
                    "database_url": redacted_url,
                    "passes": pass_results,
                },
                output_tail=sub.output_tail,
            )

        p_secs = time.monotonic() - pt0
        combined = _combine_output(proc)
        tail = _tail_lines(combined)
        pass_results.append(
            {
                "pass": pass_num,
                "returncode": proc.returncode,
                "seconds": round(p_secs, 3),
            }
        )
        if proc.returncode != 0:
            sub = SubcheckResult(
                name=f"db-apply-{pass_num}",
                status="FAIL",
                seconds=p_secs,
                detail=f"psql pass {pass_num}/2 exited {proc.returncode}",
                command=redacted_cmd,
                returncode=proc.returncode,
                output_tail=tail,
            )
            subchecks.append(sub)
            return CheckResult(
                name="schema-x2",
                label="schema-x2 (db x2)",
                mode="db x2",
                status="FAIL",
                seconds=time.monotonic() - t0,
                detail=f"schema apply pass {pass_num}/2 failed (exit {proc.returncode}) against {redacted_url}",
                subchecks=tuple(subchecks),
                metadata={
                    "schema_path": str(schema_path),
                    "database_url": redacted_url,
                    "statements": lint.statements,
                    "dollar_blocks": lint.dollar_blocks,
                    "passes": pass_results,
                },
                output_tail=tail,
            )

        subchecks.append(
            SubcheckResult(
                name=f"db-apply-{pass_num}",
                status="PASS",
                seconds=p_secs,
                detail=f"psql pass {pass_num}/2 succeeded in {p_secs:.2f}s",
                command=redacted_cmd,
                returncode=0,
            )
        )

    return CheckResult(
        name="schema-x2",
        label="schema-x2 (db x2)",
        mode="db x2",
        status="PASS",
        seconds=time.monotonic() - t0,
        detail=(
            f"lexical OK ({lint.statements} stmts) + 2x psql apply succeeded against {redacted_url}"
        ),
        subchecks=tuple(subchecks),
        metadata={
            "schema_path": str(schema_path),
            "database_url": redacted_url,
            "statements": lint.statements,
            "dollar_blocks": lint.dollar_blocks,
            "do_blocks": lint.do_blocks,
            "db_applied": True,
            "passes": pass_results,
        },
    )


# ---------------------------------------------------------------------------
# Check 2: markers
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class MarkerHit:
    path: str
    line: int
    marker: str
    text: str


def scan_bytes_for_conflict_markers(rel_path: str, data: bytes) -> list[MarkerHit]:
    """Scan raw file bytes for git merge conflict markers.

    Ignores binary files (NUL byte in first 8 KiB) and avoids false positives on:
      - SQL/code divider comments (`-- =======`, `# =======`, `/* ======= */`)
      - Markdown / reST setext H1 underlines (`Title\\n=======`) when the file
        has no `<<<<<<<` / `>>>>>>>` markers and the preceding line is a heading.
    """
    if b"\x00" in data[:8192]:
        return []

    raw_lines = [line.rstrip(b"\r") for line in data.splitlines()]
    ext = Path(rel_path).suffix.lower()
    is_doc = ext in _DOC_SETEXT_EXTS

    has_open_or_close = any(
        _CONFLICT_OPEN_RE.match(ln) or _CONFLICT_CLOSE_RE.match(ln)
        for ln in raw_lines
    )

    hits: list[MarkerHit] = []
    in_conflict = False
    for idx, line in enumerate(raw_lines):
        lineno = idx + 1
        if _CONFLICT_OPEN_RE.match(line):
            in_conflict = True
            hits.append(
                MarkerHit(
                    path=rel_path,
                    line=lineno,
                    marker="<<<<<<<",
                    text=line.decode("utf-8", "replace")[:80],
                )
            )
        elif _CONFLICT_CLOSE_RE.match(line):
            in_conflict = False
            hits.append(
                MarkerHit(
                    path=rel_path,
                    line=lineno,
                    marker=">>>>>>>",
                    text=line.decode("utf-8", "replace")[:80],
                )
            )
        elif _CONFLICT_BASE_RE.match(line) and (in_conflict or not is_doc):
            hits.append(
                MarkerHit(
                    path=rel_path,
                    line=lineno,
                    marker="|||||||",
                    text=line.decode("utf-8", "replace")[:80],
                )
            )
        elif _CONFLICT_MID_RE.match(line):
            if is_doc and not has_open_or_close:
                prev_nonempty = idx > 0 and bool(raw_lines[idx - 1].strip())
                if prev_nonempty:
                    # Valid Markdown / reST Setext H1 heading underline.
                    continue
            hits.append(
                MarkerHit(
                    path=rel_path,
                    line=lineno,
                    marker="=======",
                    text=line.decode("utf-8", "replace")[:80],
                )
            )

    return hits


def run_markers(
    config: GateConfig,
    *,
    run_cmd: CommandRunner = _default_run_cmd,
) -> CheckResult:
    t0 = time.monotonic()
    proc = run_cmd(("git", "ls-files", "-z"), cwd=config.repo_root)
    if proc.returncode != 0:
        tail = _tail_lines(_combine_output(proc))
        return CheckResult(
            name="markers",
            label="markers",
            mode="git ls-files",
            status="FAIL",
            seconds=time.monotonic() - t0,
            detail=f"git ls-files failed (exit {proc.returncode})",
            output_tail=tail,
        )

    rel_paths = [p for p in proc.stdout.split("\0") if p]
    scanned = 0
    hits: list[MarkerHit] = []
    for rel in rel_paths:
        full = config.repo_root / rel
        if full.is_symlink() or not full.is_file():
            continue
        try:
            data = full.read_bytes()
        except OSError:
            continue
        scanned += 1
        hits.extend(scan_bytes_for_conflict_markers(rel, data))

    elapsed = time.monotonic() - t0
    if hits:
        preview = ", ".join(f"{h.path}:{h.line}" for h in hits[:5])
        if len(hits) > 5:
            preview += f" (+{len(hits) - 5} more)"
        lines = [f"{h.path}:{h.line}: {h.text}" for h in hits[:50]]
        return CheckResult(
            name="markers",
            label="markers",
            mode="git ls-files",
            status="FAIL",
            seconds=elapsed,
            detail=f"{len(hits)} conflict marker(s) in {scanned} tracked files: {preview}",
            metadata={
                "scanned_files": scanned,
                "hit_count": len(hits),
                "hits": [dataclasses.asdict(h) for h in hits[:100]],
            },
            output_tail="\n".join(lines),
        )

    return CheckResult(
        name="markers",
        label="markers",
        mode="git ls-files",
        status="PASS",
        seconds=elapsed,
        detail=f"0 conflict markers across {scanned} tracked files",
        metadata={"scanned_files": scanned, "hit_count": 0},
    )


# ---------------------------------------------------------------------------
# Check 3: web-types
# ---------------------------------------------------------------------------


def _resolve_web_tsc(
    repo_root: Path,
    web_node_modules: Path | None,
) -> tuple[tuple[str, ...] | None, dict[str, str], str]:
    """Return (command, extra_env, mode_label) for running tsc --noEmit in apps/web."""
    web_dir = repo_root / "apps" / "web"
    extra_env: dict[str, str] = {}

    if web_node_modules is not None:
        nm = web_node_modules.expanduser().resolve()
        candidates = (
            nm / ".bin" / "tsc",
            nm / "node_modules" / ".bin" / "tsc",
            nm / "typescript" / "bin" / "tsc",
        )
        for cand in candidates:
            if cand.is_file() and os.access(cand, os.X_OK):
                nm_root = cand.parent.parent if cand.parent.name == ".bin" else nm
                extra_env["NODE_PATH"] = str(nm_root)
                extra_env["PATH"] = f"{cand.parent}{os.pathsep}{os.environ.get('PATH', '')}"
                return (str(cand), "--noEmit"), extra_env, "web-node-modules"
        return None, extra_env, f"missing tsc under --web-node-modules={nm}"

    for local_tsc in (
        web_dir / "node_modules" / ".bin" / "tsc",
        repo_root / "node_modules" / ".bin" / "tsc",
    ):
        if local_tsc.is_file() and os.access(local_tsc, os.X_OK):
            return (str(local_tsc), "--noEmit"), extra_env, "local tsc"

    pnpm_bin = shutil.which("pnpm")
    if pnpm_bin:
        return (pnpm_bin, "exec", "tsc", "--noEmit"), extra_env, "pnpm exec tsc"

    return None, extra_env, "unavailable"


def run_web_types(
    config: GateConfig,
    *,
    run_cmd: CommandRunner = _default_run_cmd,
) -> CheckResult:
    t0 = time.monotonic()
    web_dir = config.repo_root / "apps" / "web"
    if not web_dir.is_dir():
        return CheckResult(
            name="web-types",
            label="web-types",
            mode="tsc",
            status="FAIL",
            seconds=time.monotonic() - t0,
            detail=f"apps/web directory not found: {web_dir}",
        )

    cmd, extra_env, mode = _resolve_web_tsc(config.repo_root, config.web_node_modules)
    if cmd is None:
        return CheckResult(
            name="web-types",
            label="web-types",
            mode=mode,
            status="FAIL",
            seconds=time.monotonic() - t0,
            detail=(
                "tsc not found (run `pnpm install --frozen-lockfile` or pass "
                f"--web-node-modules <path>; {mode})"
            ),
            metadata={"web_dir": str(web_dir)},
        )

    env = dict(os.environ)
    env.update(extra_env)
    temp_nm_link: Path | None = None
    if config.web_node_modules is not None and extra_env.get("NODE_PATH"):
        target_nm = Path(extra_env["NODE_PATH"])
        local_nm = web_dir / "node_modules"
        if target_nm.is_dir() and not local_nm.exists() and not local_nm.is_symlink():
            local_nm.symlink_to(target_nm)
            temp_nm_link = local_nm
    try:
        proc = run_cmd(cmd, cwd=web_dir, env=env)
    except OSError as exc:
        return CheckResult(
            name="web-types",
            label="web-types",
            mode=mode,
            status="FAIL",
            seconds=time.monotonic() - t0,
            detail=f"failed to run tsc: {exc}",
            output_tail=str(exc),
        )
    finally:
        if temp_nm_link is not None and temp_nm_link.is_symlink():
            temp_nm_link.unlink()

    elapsed = time.monotonic() - t0
    combined = _combine_output(proc)
    tail = _tail_lines(combined)
    if proc.returncode != 0:
        error_lines = [ln for ln in combined.splitlines() if "error TS" in ln]
        summary = (
            f"tsc --noEmit failed ({len(error_lines)} TS error(s), exit {proc.returncode})"
            if error_lines
            else f"tsc --noEmit failed (exit {proc.returncode})"
        )
        return CheckResult(
            name="web-types",
            label="web-types",
            mode=mode,
            status="FAIL",
            seconds=elapsed,
            detail=summary,
            metadata={"command": list(cmd), "returncode": proc.returncode},
            output_tail=tail,
        )

    return CheckResult(
        name="web-types",
        label="web-types",
        mode=mode,
        status="PASS",
        seconds=elapsed,
        detail=f"tsc --noEmit passed ({mode})",
        metadata={"command": list(cmd), "returncode": 0},
    )


# ---------------------------------------------------------------------------
# Check 4: py3.11
# ---------------------------------------------------------------------------


def _build_pythonpath(repo_root: Path, existing: str | None) -> str:
    entries = [str(repo_root), str(repo_root / "engine")]
    if existing:
        entries.append(existing)
    return os.pathsep.join(entries)


def run_py311(
    config: GateConfig,
    *,
    run_cmd: CommandRunner = _default_run_cmd,
) -> CheckResult:
    t0 = time.monotonic()
    py = config.python_bin
    subchecks: list[SubcheckResult] = []
    min_major, min_minor = config.min_python

    # 1. Verify Python runtime version >= min_python
    vt0 = time.monotonic()
    try:
        ver_proc = run_cmd((py, "--version"), cwd=config.repo_root)
    except OSError as exc:
        sub = SubcheckResult(
            name="python-version",
            status="FAIL",
            seconds=time.monotonic() - vt0,
            detail=f"failed to execute {py}: {exc}",
            command=(py, "--version"),
            output_tail=str(exc),
        )
        return CheckResult(
            name="py3.11",
            label="py3.11",
            mode="python",
            status="FAIL",
            seconds=time.monotonic() - t0,
            detail=sub.detail,
            subchecks=(sub,),
            output_tail=sub.output_tail,
        )

    ver_out = _combine_output(ver_proc).strip()
    ver_match = _PY_VERSION_RE.search(ver_out)
    ver_secs = time.monotonic() - vt0
    if ver_proc.returncode != 0 or ver_match is None:
        subchecks.append(
            SubcheckResult(
                name="python-version",
                status="FAIL",
                seconds=ver_secs,
                detail=f"could not parse Python version from {ver_out!r}",
                command=(py, "--version"),
                returncode=ver_proc.returncode,
                output_tail=ver_out,
            )
        )
    else:
        maj, minor = int(ver_match.group(1)), int(ver_match.group(2))
        patch = ver_match.group(3) or "0"
        ver_str = f"{maj}.{minor}.{patch}"
        ok_ver = (maj, minor) >= (min_major, min_minor)
        subchecks.append(
            SubcheckResult(
                name="python-version",
                status="PASS" if ok_ver else "FAIL",
                seconds=ver_secs,
                detail=(
                    f"Python {ver_str} (>= {min_major}.{min_minor})"
                    if ok_ver
                    else f"Python {ver_str} is below required >= {min_major}.{min_minor}"
                ),
                command=(py, "--version"),
                returncode=ver_proc.returncode,
                output_tail="" if ok_ver else ver_out,
            )
        )

    # 2. ruff check --select E9,F63,F7,F82 engine apps scripts
    rt0 = time.monotonic()
    ruff_cmd = (py, "-m", "ruff", "check", "--select", RUFF_SELECT, *PYTHON_TARGETS)
    ruff_proc = run_cmd(ruff_cmd, cwd=config.repo_root)
    ruff_out = _combine_output(ruff_proc)
    if ruff_proc.returncode != 0 and "No module named ruff" in ruff_out:
        sibling_ruff = Path(py).parent / "ruff"
        fallback_ruff = str(sibling_ruff) if sibling_ruff.is_file() else shutil.which("ruff")
        if fallback_ruff:
            ruff_cmd = (fallback_ruff, "check", "--select", RUFF_SELECT, *PYTHON_TARGETS)
            ruff_proc = run_cmd(ruff_cmd, cwd=config.repo_root)
            ruff_out = _combine_output(ruff_proc)
    ruff_secs = time.monotonic() - rt0
    subchecks.append(
        SubcheckResult(
            name="ruff",
            status="PASS" if ruff_proc.returncode == 0 else "FAIL",
            seconds=ruff_secs,
            detail=(
                f"ruff --select {RUFF_SELECT} clean"
                if ruff_proc.returncode == 0
                else f"ruff exited {ruff_proc.returncode}"
            ),
            command=ruff_cmd,
            returncode=ruff_proc.returncode,
            output_tail="" if ruff_proc.returncode == 0 else _tail_lines(ruff_out),
        )
    )

    # 3. python -m compileall -q engine apps scripts
    ct0 = time.monotonic()
    comp_cmd = (py, "-m", "compileall", "-q", *PYTHON_TARGETS)
    comp_proc = run_cmd(comp_cmd, cwd=config.repo_root)
    comp_out = _combine_output(comp_proc)
    comp_secs = time.monotonic() - ct0
    subchecks.append(
        SubcheckResult(
            name="compileall",
            status="PASS" if comp_proc.returncode == 0 else "FAIL",
            seconds=comp_secs,
            detail=(
                "compileall clean (engine, apps, scripts)"
                if comp_proc.returncode == 0
                else f"compileall exited {comp_proc.returncode}"
            ),
            command=comp_cmd,
            returncode=comp_proc.returncode,
            output_tail="" if comp_proc.returncode == 0 else _tail_lines(comp_out),
        )
    )

    # 4. scripts/known_failures.py check
    kt0 = time.monotonic()
    kf_cmd = (py, "scripts/known_failures.py", "check")
    kf_proc = run_cmd(kf_cmd, cwd=config.repo_root)
    kf_out = _combine_output(kf_proc)
    kf_secs = time.monotonic() - kt0
    kf_summary = kf_out.strip().splitlines()[-1] if kf_out.strip() else "baselines valid"
    subchecks.append(
        SubcheckResult(
            name="known-failures-check",
            status="PASS" if kf_proc.returncode == 0 else "FAIL",
            seconds=kf_secs,
            detail=(
                kf_summary
                if kf_proc.returncode == 0
                else f"known_failures.py check exited {kf_proc.returncode}"
            ),
            command=kf_cmd,
            returncode=kf_proc.returncode,
            output_tail="" if kf_proc.returncode == 0 else _tail_lines(kf_out),
        )
    )

    # 5. PYTHONPATH=".:engine" python -m apps.api.tests.identity_matrix (0 undeclared)
    it0 = time.monotonic()
    id_cmd = (py, "-m", "apps.api.tests.identity_matrix")
    id_env = dict(os.environ)
    id_env["PYTHONPATH"] = _build_pythonpath(config.repo_root, id_env.get("PYTHONPATH"))
    id_proc = run_cmd(id_cmd, cwd=config.repo_root, env=id_env)
    id_out = _combine_output(id_proc)
    id_secs = time.monotonic() - it0

    undecl_matches = _UNDECLARED_RE.findall(id_out)
    undecl_counts = [int(x) for x in undecl_matches]
    has_zero_undeclared = bool(undecl_counts) and all(c == 0 for c in undecl_counts)
    nonzero_undeclared = [c for c in undecl_counts if c > 0]
    id_ok = id_proc.returncode == 0 and has_zero_undeclared

    if id_proc.returncode != 0:
        id_detail = f"identity_matrix exited {id_proc.returncode}"
    elif nonzero_undeclared:
        id_detail = f"identity_matrix reported {nonzero_undeclared[0]} undeclared operation(s)"
    elif not undecl_counts:
        id_detail = "identity_matrix output did not confirm '0 undeclared'"
    else:
        coverage_line = next(
            (ln.strip() for ln in id_out.splitlines() if "undeclared" in ln.lower()),
            "0 undeclared operations",
        )
        id_detail = coverage_line

    subchecks.append(
        SubcheckResult(
            name="identity-matrix",
            status="PASS" if id_ok else "FAIL",
            seconds=id_secs,
            detail=id_detail,
            command=id_cmd,
            returncode=id_proc.returncode,
            output_tail="" if id_ok else _tail_lines(id_out),
        )
    )

    failed = [s for s in subchecks if s.status != "PASS"]
    elapsed = time.monotonic() - t0
    if failed:
        fail_summary = "; ".join(f"{s.name}: {s.detail}" for s in failed)
        fail_tails = "\n\n".join(
            f"--- {s.name} ---\n{s.output_tail or s.detail}" for s in failed
        )
        return CheckResult(
            name="py3.11",
            label="py3.11",
            mode=f">={min_major}.{min_minor}",
            status="FAIL",
            seconds=elapsed,
            detail=fail_summary,
            subchecks=tuple(subchecks),
            metadata={"failed_subchecks": [s.name for s in failed]},
            output_tail=_tail_lines(fail_tails, max_lines=40, max_chars=3600),
        )

    ver_summary = subchecks[0].detail
    return CheckResult(
        name="py3.11",
        label="py3.11",
        mode=f">={min_major}.{min_minor}",
        status="PASS",
        seconds=elapsed,
        detail=f"{ver_summary}; ruff, compileall, known-failures, identity-matrix (0 undeclared) OK",
        subchecks=tuple(subchecks),
        metadata={"passed_subchecks": [s.name for s in subchecks]},
    )


# ---------------------------------------------------------------------------
# Check 5: p0-tier
# ---------------------------------------------------------------------------


def run_p0_tier(
    config: GateConfig,
    *,
    run_cmd: CommandRunner = _default_run_cmd,
) -> CheckResult:
    t0 = time.monotonic()
    script_path = config.repo_root / "scripts" / "test-tier.sh"
    if not script_path.is_file():
        return CheckResult(
            name="p0-tier",
            label=f"p0-tier ({config.tier})",
            mode=config.tier,
            status="FAIL",
            seconds=time.monotonic() - t0,
            detail=f"test-tier runner not found: {script_path}",
        )

    cmd_list = ["bash", str(script_path), config.tier]
    if config.tier == "changed" and config.since:
        cmd_list.extend(["--since", config.since])
    cmd = tuple(cmd_list)

    env = dict(os.environ)
    py_dir = str(Path(config.python_bin).parent)
    if py_dir and py_dir not in env.get("PATH", "").split(os.pathsep):
        env["PATH"] = f"{py_dir}{os.pathsep}{env.get('PATH', '')}"
    if config.database_url and not config.offline and not env.get("BOSS_TEST_PG_URL"):
        env["BOSS_TEST_PG_URL"] = derive_pg_server_url(config.database_url)

    try:
        proc = run_cmd(cmd, cwd=config.repo_root, env=env)
    except OSError as exc:
        return CheckResult(
            name="p0-tier",
            label=f"p0-tier ({config.tier})",
            mode=config.tier,
            status="FAIL",
            seconds=time.monotonic() - t0,
            detail=f"failed to invoke test-tier.sh: {exc}",
            output_tail=str(exc),
        )

    elapsed = time.monotonic() - t0
    combined = _combine_output(proc)
    tail = _tail_lines(combined)
    summary_lines = [
        ln.strip()
        for ln in combined.splitlines()
        if ln.strip().startswith(("== tier ", "problems:", "known failures"))
    ]
    summary_hint = "; ".join(summary_lines[-2:]) if summary_lines else ""

    if proc.returncode != 0:
        detail = f"scripts/test-tier.sh {config.tier} exited {proc.returncode}"
        if summary_hint:
            detail += f" ({summary_hint})"
        return CheckResult(
            name="p0-tier",
            label=f"p0-tier ({config.tier})",
            mode=config.tier,
            status="FAIL",
            seconds=elapsed,
            detail=detail,
            metadata={"tier": config.tier, "returncode": proc.returncode},
            output_tail=tail,
        )

    detail = f"scripts/test-tier.sh {config.tier} passed"
    if summary_hint:
        detail += f" ({summary_hint})"
    return CheckResult(
        name="p0-tier",
        label=f"p0-tier ({config.tier})",
        mode=config.tier,
        status="PASS",
        seconds=elapsed,
        detail=detail,
        metadata={"tier": config.tier, "returncode": 0},
    )


# ---------------------------------------------------------------------------
# Orchestration & Reporting
# ---------------------------------------------------------------------------


CHECK_DISPATCH: dict[str, Callable[..., CheckResult]] = {
    "schema-x2": run_schema_x2,
    "markers": run_markers,
    "web-types": run_web_types,
    "py3.11": run_py311,
    "p0-tier": run_p0_tier,
}


def resolve_selected_checks(
    only_csv: str | None,
    skip_csv: str | None,
) -> tuple[str, ...]:
    """Resolve and validate the ordered tuple of checks to run."""
    if only_csv is not None:
        raw_only = [c.strip() for c in only_csv.split(",") if c.strip()]
        unknown = [c for c in raw_only if c not in ALL_CHECKS]
        if unknown:
            raise ValueError(
                f"unknown check(s) in --only: {', '.join(unknown)} "
                f"(valid: {', '.join(ALL_CHECKS)})"
            )
        selected = [c for c in ALL_CHECKS if c in set(raw_only)]
    else:
        selected = list(ALL_CHECKS)

    if skip_csv is not None:
        raw_skip = [c.strip() for c in skip_csv.split(",") if c.strip()]
        unknown = [c for c in raw_skip if c not in ALL_CHECKS]
        if unknown:
            raise ValueError(
                f"unknown check(s) in --skip: {', '.join(unknown)} "
                f"(valid: {', '.join(ALL_CHECKS)})"
            )
        skip_set = set(raw_skip)
        selected = [c for c in selected if c not in skip_set]

    if not selected:
        raise ValueError("no checks selected after applying --only/--skip")
    return tuple(selected)


def _git_sha(repo_root: Path, run_cmd: CommandRunner = _default_run_cmd) -> str:
    try:
        proc = run_cmd(("git", "rev-parse", "--short", "HEAD"), cwd=repo_root)
        if proc.returncode == 0:
            return proc.stdout.strip()
    except OSError:
        pass
    return "unknown"


@dataclasses.dataclass(frozen=True)
class GateReport:
    gate: str
    ticket: str
    status: str  # "PASS" | "FAIL"
    exit_code: int
    timestamp_utc: str
    repo_root: str
    git_sha: str
    selected_checks: tuple[str, ...]
    total_seconds: float
    checks: tuple[CheckResult, ...]

    def to_dict(self) -> dict[str, Any]:
        passed = sum(1 for c in self.checks if c.status == "PASS")
        failed = sum(1 for c in self.checks if c.status == "FAIL")
        skipped = sum(1 for c in self.checks if c.status == "SKIP")
        return {
            "gate": self.gate,
            "ticket": self.ticket,
            "status": self.status,
            "exit_code": self.exit_code,
            "timestamp_utc": self.timestamp_utc,
            "repo_root": self.repo_root,
            "git_sha": self.git_sha,
            "selected_checks": list(self.selected_checks),
            "total_seconds": round(self.total_seconds, 3),
            "summary": {
                "total": len(self.checks),
                "passed": passed,
                "failed": failed,
                "skipped": skipped,
            },
            "checks": [c.to_dict() for c in self.checks],
        }


def run_gate(
    config: GateConfig,
    *,
    run_cmd: CommandRunner = _default_run_cmd,
) -> GateReport:
    t0 = time.monotonic()
    results: list[CheckResult] = []
    any_failed = False

    for check_name in config.selected_checks:
        if any_failed and config.fail_fast:
            results.append(
                CheckResult(
                    name=check_name,
                    label=check_name,
                    mode="fail-fast",
                    status="SKIP",
                    seconds=0.0,
                    detail="skipped due to --fail-fast after earlier failure",
                )
            )
            continue
        fn = CHECK_DISPATCH[check_name]
        res = fn(config, run_cmd=run_cmd)
        results.append(res)
        if res.status != "PASS":
            any_failed = True

    total_seconds = time.monotonic() - t0
    passed_all = bool(results) and all(r.status == "PASS" for r in results)
    return GateReport(
        gate=GATE_NAME,
        ticket=TICKET_ID,
        status="PASS" if passed_all else "FAIL",
        exit_code=0 if passed_all else 1,
        timestamp_utc=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        repo_root=str(config.repo_root),
        git_sha=_git_sha(config.repo_root, run_cmd=run_cmd),
        selected_checks=config.selected_checks,
        total_seconds=total_seconds,
        checks=tuple(results),
    )


def format_table(report: GateReport) -> str:
    """Render an aligned PASS/FAIL summary table for stdout."""
    headers = ("CHECK", "MODE", "STATUS", "SECS", "DETAIL")
    rows = [
        (
            c.label,
            c.mode,
            c.status,
            f"{c.seconds:.2f}s",
            c.detail,
        )
        for c in report.checks
    ]
    widths = [
        max(len(headers[col]), *(len(r[col]) for r in rows))
        for col in range(4)
    ]

    def fmt_row(cols: Sequence[str]) -> str:
        return (
            f"{cols[0]:<{widths[0]}}  "
            f"{cols[1]:<{widths[1]}}  "
            f"{cols[2]:<{widths[2]}}  "
            f"{cols[3]:>{widths[3]}}  "
            f"{cols[4]}"
        )

    lines = [
        f"== {report.gate} ({report.ticket}) @ {report.git_sha}",
        fmt_row(headers),
        "-" * (sum(widths) + 14 + 32),
    ]
    lines.extend(fmt_row(r) for r in rows)

    passed = sum(1 for c in report.checks if c.status == "PASS")
    failed = sum(1 for c in report.checks if c.status == "FAIL")
    skipped = sum(1 for c in report.checks if c.status == "SKIP")
    lines.append(
        f"== {report.gate}: {report.status} "
        f"({passed}/{len(report.checks)} passed, {failed} failed, {skipped} skipped, "
        f"{report.total_seconds:.2f}s)"
    )

    for c in report.checks:
        if c.status == "FAIL" and c.output_tail:
            lines.append("")
            lines.append(f"--- FAIL detail: {c.label} ---")
            lines.append(c.output_tail)

    return "\n".join(lines) + "\n"


def format_markdown(report: GateReport) -> str:
    """Render a GitHub Step Summary-ready Markdown report."""
    badge = "PASS" if report.status == "PASS" else "FAIL"
    passed = sum(1 for c in report.checks if c.status == "PASS")
    failed = sum(1 for c in report.checks if c.status == "FAIL")
    skipped = sum(1 for c in report.checks if c.status == "SKIP")

    def esc(val: str) -> str:
        return val.replace("|", "\\|").replace("\n", " ")

    lines = [
        f"## BOSS Merge Gate (`{report.gate}`) — **{badge}**",
        "",
        (
            f"- **Commit:** `{report.git_sha}` | **Passed:** `{passed}/{len(report.checks)}` "
            f"| **Failed:** `{failed}` | **Skipped:** `{skipped}` "
            f"| **Duration:** `{report.total_seconds:.2f}s` | **UTC:** `{report.timestamp_utc}`"
        ),
        "",
        "| Check | Mode | Status | Time | Detail |",
        "| --- | --- | --- | ---: | --- |",
    ]

    for c in report.checks:
        status_cell = f"**{c.status}**"
        lines.append(
            f"| `{esc(c.label)}` | `{esc(c.mode)}` | {status_cell} | "
            f"{c.seconds:.2f}s | {esc(c.detail)} |"
        )

    failed_checks = [c for c in report.checks if c.status == "FAIL" and c.output_tail]
    if failed_checks:
        lines.append("")
        lines.append("### Failure Diagnostics")
        for c in failed_checks:
            lines.append("")
            lines.append(f"<details><summary><code>{esc(c.label)}</code> output</summary>")
            lines.append("")
            lines.append("```text")
            lines.append(c.output_tail)
            lines.append("```")
            lines.append("</details>")

    return "\n".join(lines) + "\n"


def write_reports(report: GateReport, config: GateConfig) -> None:
    if config.json_out is not None:
        config.json_out.parent.mkdir(parents=True, exist_ok=True)
        config.json_out.write_text(
            json.dumps(report.to_dict(), indent=2) + "\n",
            encoding="utf-8",
        )
    if config.markdown_out is not None:
        config.markdown_out.parent.mkdir(parents=True, exist_ok=True)
        config.markdown_out.write_text(
            format_markdown(report),
            encoding="utf-8",
        )


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="boss-merge-gate",
        description="Reproducible in-repo CI boss/merge-gate runner (BOSSAPP-1547).",
    )
    ap.add_argument(
        "--only",
        default=None,
        help=f"Comma-separated subset of checks to run ({','.join(ALL_CHECKS)}).",
    )
    ap.add_argument(
        "--skip",
        default=None,
        help=f"Comma-separated checks to skip ({','.join(ALL_CHECKS)}).",
    )
    ap.add_argument(
        "--tier",
        default="P0",
        choices=VALID_TIERS,
        help="Test tier passed to scripts/test-tier.sh for p0-tier (default: P0).",
    )
    ap.add_argument(
        "--since",
        default=None,
        help="Git ref passed to `scripts/test-tier.sh changed --since <ref>`.",
    )
    ap.add_argument(
        "--database-url",
        default=None,
        help="Postgres URL for live 2x schema apply (defaults to DATABASE_URL env unless --offline).",
    )
    ap.add_argument(
        "--offline",
        action="store_true",
        help="Force schema-x2 lexical/lint-only mode even if DATABASE_URL is set.",
    )
    ap.add_argument(
        "--web-node-modules",
        default=None,
        help="Override node_modules directory for apps/web tsc (useful in git worktrees).",
    )
    ap.add_argument(
        "--python",
        default=sys.executable,
        help="Python interpreter for py3.11 checks (default: current interpreter).",
    )
    ap.add_argument(
        "--psql",
        default=None,
        help="Path to psql executable for schema-x2 DB apply (default: psql on PATH).",
    )
    ap.add_argument(
        "--schema-path",
        default=None,
        help="Override path to db/schema.sql.",
    )
    ap.add_argument(
        "--repo-root",
        default=str(ROOT),
        help="Override repository root directory.",
    )
    ap.add_argument(
        "--fail-fast",
        action="store_true",
        help="Stop running subsequent checks after the first failure.",
    )
    ap.add_argument(
        "--json",
        dest="json_out",
        default=None,
        help="Write machine-readable JSON report to this path.",
    )
    ap.add_argument(
        "--markdown",
        dest="markdown_out",
        default=None,
        help="Write GitHub Step Summary-ready Markdown report to this path.",
    )
    return ap


def main(
    argv: Sequence[str] | None = None,
    *,
    run_cmd: CommandRunner = _default_run_cmd,
) -> int:
    ap = build_arg_parser()
    args = ap.parse_args(list(argv) if argv is not None else None)

    try:
        selected = resolve_selected_checks(args.only, args.skip)
    except ValueError as exc:
        print(f"boss-merge-gate: {exc}", file=sys.stderr)
        return 2

    db_url = args.database_url
    if db_url is None and not args.offline:
        db_url = os.environ.get("DATABASE_URL") or None

    web_nm_arg = args.web_node_modules or os.environ.get("BOSS_WEB_NODE_MODULES")
    config = GateConfig(
        repo_root=Path(args.repo_root).resolve(),
        selected_checks=selected,
        tier=args.tier,
        since=args.since,
        database_url=db_url,
        offline=bool(args.offline),
        web_node_modules=Path(web_nm_arg) if web_nm_arg else None,
        python_bin=args.python,
        psql_bin=args.psql,
        schema_path=Path(args.schema_path) if args.schema_path else None,
        fail_fast=bool(args.fail_fast),
        json_out=Path(args.json_out) if args.json_out else None,
        markdown_out=Path(args.markdown_out) if args.markdown_out else None,
    )

    report = run_gate(config, run_cmd=run_cmd)
    write_reports(report, config)
    sys.stdout.write(format_table(report))
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
