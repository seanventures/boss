"""Run tags and run search (BOSSAPP-1519).

A run was found by its workflow, its status and its title, and nothing else: "every run this
release train started", "the runs for customer ticket 42", "the nightly smoke runs" had no answer
but scrolling. A TAG is a key=value label on a run — set when it starts (the API's and the
agent's `start_workflow`) or by one of its steps (`run_tags` in the step's output, or in the
step's spec) — and every run list, the bulk actions and `boss runs` filter on them.

BOUNDED, because a label set by a model or a step is input: at most MAX_TAGS per run, keys
`[a-z][a-z0-9_.:-]*` up to MAX_KEY characters, values up to MAX_VALUE characters, always strings.
A start or a person asking for more is refused with the rule; a step that over-reaches has the
excess dropped and logged — a label never fails the work it labels.

THE FILTER is one shape (`RunFilter`) for every reader, so the console's chips, the preview count
and the purge that follows it select the same rows. It always names ONE project: a filter can
never reach another project's runs.
"""
from __future__ import annotations

import base64
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from .core import emit_event

logger = logging.getLogger(__name__)

MAX_TAGS = 32
MAX_KEY = 64
MAX_VALUE = 256
#: Filter terms per query: a search is a handful of labels, not a document.
MAX_FILTER_TERMS = 8
KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_.:-]*$")
#: The run states a filter may name (workflow_runs.status's CHECK).
RUN_STATES = frozenset({
    "queued", "validating", "running", "waiting", "paused", "blocked", "completed", "failed",
    "deadlettered", "cancelled", "compensating", "compensated",
})


class RunTagError(ValueError):
    """A tag or filter that breaks the rules; the message says which rule."""


def _key(raw: Any) -> str:
    key = str(raw if raw is not None else "").strip().lower()
    if not key or len(key) > MAX_KEY or not KEY_PATTERN.match(key):
        raise RunTagError(
            f"tag key {str(raw)[:80]!r} is not allowed: a key starts with a letter, uses "
            f"a-z 0-9 _ . : - and is at most {MAX_KEY} characters")
    from ..identity.redaction import is_sensitive_key

    if is_sensitive_key(key):
        # Tags are shown on every list and copied into audit records: never a credential.
        raise RunTagError(f"tag key {key!r} names a credential; tags are shown everywhere")
    return key


def _value(key: str, raw: Any) -> str:
    if isinstance(raw, bool):
        raw = "true" if raw else "false"
    if not isinstance(raw, (str, int, float)):
        raise RunTagError(f"tag {key!r}: a value is a string, not {type(raw).__name__}")
    value = str(raw).strip()
    if len(value) > MAX_VALUE:
        raise RunTagError(f"tag {key!r}: a value is at most {MAX_VALUE} characters")
    if any(ord(ch) < 32 for ch in value):
        raise RunTagError(f"tag {key!r}: a value has no control characters")
    from ..identity.redaction import redact_text

    if redact_text(value) != value:
        raise RunTagError(f"tag {key!r}: the value looks like a credential; tags are shown everywhere")
    return value


def _pairs(raw: Any) -> list[tuple[str, Any]]:
    """`{k: v}`, or a list of `"k=v"` strings (the CLI's and a query string's form)."""
    if raw is None:
        return []
    if isinstance(raw, Mapping):
        return list(raw.items())
    if isinstance(raw, (list, tuple)):
        out = []
        for item in raw:
            text_item = str(item)
            if "=" not in text_item:
                raise RunTagError(f"tag {text_item[:80]!r} is not key=value")
            k, v = text_item.split("=", 1)
            out.append((k, v))
        return out
    raise RunTagError("tags are an object of key: value, or a list of key=value")


def clean_tags(raw: Any) -> dict[str, str]:
    """Validated tags, or RunTagError. Refuses more than MAX_TAGS."""
    out: dict[str, str] = {}
    for k, v in _pairs(raw):
        key = _key(k)
        out[key] = _value(key, v)
    if len(out) > MAX_TAGS:
        raise RunTagError(f"a run carries at most {MAX_TAGS} tags; {len(out)} were given")
    return out


def tags_of(value: Any) -> dict[str, str]:
    """A stored tags column as a dict (psycopg hands JSONB over decoded; text in some paths)."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return {str(k): str(v) for k, v in value.items()} if isinstance(value, dict) else {}


def set_tags(connection: Connection, project_id: str, run_id: str, *, actor: str,
             tags: Any = None, remove: Iterable[str] = ()) -> dict[str, str]:
    """Add or change `tags` and drop the keys in `remove` on one run of this project. Returns the
    run's tags afterwards. The total stays within MAX_TAGS, or nothing changes."""
    from .workflows import WorkflowNotFoundError

    wanted = clean_tags(tags)
    dropped = [_key(k) for k in remove or ()]
    row = connection.execute(
        text("SELECT tags FROM workflow_runs WHERE id = :id AND project_id = :p FOR UPDATE"),
        {"id": run_id, "p": project_id},
    ).first()
    if row is None:
        raise WorkflowNotFoundError("Workflow run not found.")
    current = tags_of(row[0])
    after = {k: v for k, v in current.items() if k not in dropped}
    after.update(wanted)
    if len(after) > MAX_TAGS:
        raise RunTagError(f"a run carries at most {MAX_TAGS} tags; this would make {len(after)}")
    if after != current:
        connection.execute(
            text("UPDATE workflow_runs SET tags = CAST(:t AS JSONB) WHERE id = :id"),
            {"t": json.dumps(after), "id": run_id},
        )
        emit_event(connection, project_id, "workflow.run_tagged", actor, "workflow_run", run_id,
                   {"set": wanted, "removed": [k for k in dropped if k in current]})
    return after


def merge_from_step(connection: Connection, run_id: str, *sources: Any) -> None:
    """A step's labels — from its spec (`run_tags`) and its output (`run_tags`) — merged onto its
    run. Never raises: a bad key or value is dropped, and once the run holds MAX_TAGS, new keys
    are dropped (an existing key may still change). Each drop is logged."""
    wanted: dict[str, str] = {}
    for source in sources:
        if not source:
            continue
        try:
            pairs = _pairs(source)
        except RunTagError as error:
            logger.warning("run %s: step tags ignored: %s", run_id, error)
            continue
        for k, v in pairs:
            try:
                key = _key(k)
                wanted[key] = _value(key, v)
            except RunTagError as error:
                logger.warning("run %s: step tag ignored: %s", run_id, error)
    if not wanted:
        return
    row = connection.execute(
        text("SELECT tags FROM workflow_runs WHERE id = :id FOR UPDATE"), {"id": run_id}).first()
    if row is None:
        return
    after = tags_of(row[0])
    for key, value in wanted.items():
        if key not in after and len(after) >= MAX_TAGS:
            logger.warning("run %s: step tag %r dropped, the run already has %d tags",
                           run_id, key, MAX_TAGS)
            continue
        after[key] = value
    connection.execute(text("UPDATE workflow_runs SET tags = CAST(:t AS JSONB) WHERE id = :id"),
                       {"t": json.dumps(after), "id": run_id})


# ── the filter ─────────────────────────────────────────────────────────────────────────────

@dataclass
class RunFilter:
    """Which runs of ONE project. Every field narrows; an empty filter is every run there.

    `tags`: key -> value, all must match. `has`: keys that must be present, any value.
    `statuses`, `workflow_keys`: any of. `run_ids`: only these (the console's selection).
    """

    tags: dict[str, str] = field(default_factory=dict)
    has: list[str] = field(default_factory=list)
    statuses: list[str] = field(default_factory=list)
    workflow_keys: list[str] = field(default_factory=list)
    run_ids: list[str] = field(default_factory=list)
    include_test: bool = False
    #: Work items the viewer may not read (BOSSAPP-876): their runs are left out, as if absent.
    #: Set by the API from the request's viewer, never by a caller.
    hidden_work_items: list[str] = field(default_factory=list)

    def is_empty(self) -> bool:
        return not (self.tags or self.has or self.statuses or self.workflow_keys or self.run_ids)

    def public(self) -> dict[str, Any]:
        """What the filter was, for a response and the purge's audit record."""
        out: dict[str, Any] = {}
        if self.tags:
            # Terms, not an object: a tag KEY is the caller's word, and the audit log refuses a
            # details key that names a credential — so tags never become keys in a record.
            out["tags"] = [f"{k}={v}" for k, v in self.tags.items()]
        if self.has:
            out["has"] = list(self.has)
        if self.statuses:
            out["status"] = list(self.statuses)
        if self.workflow_keys:
            out["workflow"] = list(self.workflow_keys)
        if self.run_ids:
            out["run_ids"] = list(self.run_ids)
        if self.include_test:
            out["include_test"] = True
        return out


def _listish(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = value.split(",")
    return [str(v).strip() for v in value if str(v).strip()]


def parse_filter(*, tag: Any = None, status: Any = None, workflow: Any = None,
                 run_ids: Any = None, include_test: bool = False,
                 max_run_ids: int = 500) -> RunFilter:
    """The filter from a request: `tag` is `k=v` terms (or `{k: v}`), a bare `k` meaning "has
    k"; `status` and `workflow` are lists or comma-separated. RunTagError on a bad term."""
    tags: dict[str, str] = {}
    has: list[str] = []
    terms: list[tuple[str, Optional[str]]] = []
    if isinstance(tag, Mapping):
        terms = [(str(k), None if v is None else v) for k, v in tag.items()]
    else:
        # One string is ONE term, as the API's repeated `tag=` is: a value may hold a comma.
        for term in [tag] if isinstance(tag, str) else [str(t) for t in tag or []]:
            if "=" in term:
                k, v = term.split("=", 1)
                terms.append((k, v))
            else:
                terms.append((term, None))
    if len(terms) > MAX_FILTER_TERMS:
        raise RunTagError(f"a search names at most {MAX_FILTER_TERMS} tags")
    for k, v in terms:
        key = _key(k)
        if v is None:
            has.append(key)
        else:
            tags[key] = _value(key, v)
    statuses = _listish(status)
    unknown = sorted(set(statuses) - RUN_STATES)
    if unknown:
        raise RunTagError(f"unknown run status {unknown[0]!r}; one of {', '.join(sorted(RUN_STATES))}")
    ids = _listish(run_ids)
    if len(ids) > max_run_ids:
        raise RunTagError(f"at most {max_run_ids} run ids at once")
    return RunFilter(tags=tags, has=has, statuses=statuses,
                     workflow_keys=_listish(workflow)[:MAX_FILTER_TERMS], run_ids=ids,
                     include_test=bool(include_test))


def where_sql(f: RunFilter, alias: str = "r", workflow_alias: str = "d") -> tuple[str, dict]:
    """The SQL that narrows `workflow_runs <alias>` (joined to `workflow_definitions
    <workflow_alias>` when the filter names a workflow) to `f`, and its parameters. Never the
    project: each caller binds `:project_id` itself, so no filter can widen it."""
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if f.tags:
        clauses.append(f"{alias}.tags @> CAST(:f_tags AS JSONB)")
        params["f_tags"] = json.dumps(f.tags)
    for i, key in enumerate(f.has):
        clauses.append(f"{alias}.tags ? :f_has_{i}")
        params[f"f_has_{i}"] = key
    if f.statuses:
        clauses.append(f"{alias}.status = ANY(:f_status)")
        params["f_status"] = list(f.statuses)
    if f.workflow_keys:
        clauses.append(f"{workflow_alias}.workflow_key = ANY(:f_workflow)")
        params["f_workflow"] = list(f.workflow_keys)
    if f.run_ids:
        clauses.append(f"{alias}.id = ANY(:f_ids)")
        params["f_ids"] = list(f.run_ids)
    if not f.include_test:
        clauses.append(f"{alias}.mode <> 'test'")
    if f.hidden_work_items:
        clauses.append(f"({alias}.work_item_id IS NULL OR NOT {alias}.work_item_id = ANY(:f_hidden))")
        params["f_hidden"] = list(f.hidden_work_items)
    return (" AND ".join(clauses) or "TRUE"), params


# ── search (lean rows, a stable cursor) ────────────────────────────────────────────────────

def _encode_cursor(created_at: datetime, run_id: str) -> str:
    raw = json.dumps([created_at.isoformat(), run_id]).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        stamp, run_id = json.loads(base64.urlsafe_b64decode(padded.encode()))
        return datetime.fromisoformat(stamp), str(run_id)
    except (ValueError, TypeError) as error:
        raise RunTagError("that cursor is not one this API gave out") from error


def _iso(value: Any) -> Optional[str]:
    return value.isoformat() if hasattr(value, "isoformat") else None


def lean_run(row: Mapping[str, Any]) -> dict[str, Any]:
    """One run as `boss runs` and the bulk preview show it: no steps, no outputs."""
    run_input = row.get("input") if isinstance(row.get("input"), dict) else {}
    title = str(run_input.get("title") or run_input.get("directive") or "")[:200] or None
    return {
        "id": row["id"], "project_id": row["project_id"], "status": row["status"],
        "workflow_key": row["workflow_key"], "workflow_name": row["workflow_name"],
        "title": title, "tags": tags_of(row.get("tags")), "mode": row.get("mode") or "normal",
        "actor": row.get("actor"),
        "created_at": _iso(row.get("created_at")), "updated_at": _iso(row.get("updated_at")),
        "completed_at": _iso(row.get("completed_at")),
    }


_LEAN_SELECT = """
    SELECT r.id, r.project_id, r.status, r.input, r.tags, r.mode, r.actor, r.work_item_id,
           r.created_at, r.updated_at, r.completed_at,
           d.workflow_key, d.name AS workflow_name
    FROM workflow_runs r
    JOIN workflow_definitions d ON d.id = r.workflow_definition_id
    WHERE r.project_id = :project_id
      AND COALESCE(d.namespace, 'system') = 'product'
"""


def search(connection: Connection, project_id: str, f: RunFilter, *, limit: int = 50,
           cursor: Optional[str] = None) -> dict[str, Any]:
    """Runs of one project matching `f`, newest first, `limit` (1..200) at a time.

    Ordered by (created_at, id), which never changes for a run, so a cursor neither skips nor
    repeats a run that moved on while a script was paging. `next_cursor` is None on the last
    page. `total` counts every match, for "showing 50 of 213"."""
    limit = max(1, min(200, int(limit or 50)))
    where, params = where_sql(f)
    params["project_id"] = project_id
    page_clause = ""
    if cursor:
        stamp, after_id = _decode_cursor(cursor)
        page_clause = " AND (r.created_at, r.id) < (:c_at, :c_id)"
        params.update(c_at=stamp, c_id=after_id)
    rows = connection.execute(
        text(_LEAN_SELECT + f" AND {where}{page_clause} "
             "ORDER BY r.created_at DESC, r.id DESC LIMIT :limit"),
        {**params, "limit": limit + 1},
    ).mappings().all()
    total = connection.execute(
        text("SELECT count(*) FROM (" + _LEAN_SELECT + f" AND {where}) x"),
        {k: v for k, v in params.items() if k not in ("c_at", "c_id")},
    ).scalar_one()
    more = len(rows) > limit
    rows = rows[:limit]
    return {
        "project_id": project_id, "filter": f.public(), "total": int(total),
        "runs": [lean_run(r) for r in rows],
        "next_cursor": _encode_cursor(rows[-1]["created_at"], rows[-1]["id"])
        if more and rows else None,
    }


def matching_ids(connection: Connection, project_id: str, f: RunFilter, *,
                 cap: int) -> tuple[list[str], int]:
    """The ids of up to `cap` matching runs, oldest first, and how many match in all."""
    where, params = where_sql(f)
    params["project_id"] = project_id
    ids = [row[0] for row in connection.execute(
        text("SELECT r.id FROM (" + _LEAN_SELECT + f" AND {where}) r "
             "ORDER BY r.created_at, r.id LIMIT :cap"),
        {**params, "cap": cap},
    ).all()]
    total = connection.execute(
        text("SELECT count(*) FROM (" + _LEAN_SELECT + f" AND {where}) x"), params,
    ).scalar_one()
    return ids, int(total)


__all__ = [
    "MAX_FILTER_TERMS", "MAX_KEY", "MAX_TAGS", "MAX_VALUE", "RunFilter", "RunTagError",
    "clean_tags", "lean_run", "matching_ids", "merge_from_step", "parse_filter", "search",
    "set_tags", "tags_of", "where_sql",
]
