"""The investigator's own tables in the pack app's Postgres (SPEC §3.1): screening requests,
screening hits with their dispositions, and narrative versions.

SQLAlchemy Core with portable types, so the same tables run on the pack's Postgres and on an
in-memory SQLite in the unit tests (no container). ``create_tables`` is idempotent; case-core's
migration runner may take the same ``METADATA`` over. Every table carries ``tenant_id``,
``created_at``, ``updated_at`` and ``created_by`` (SPEC §3).
"""
from __future__ import annotations

import json
from typing import Any, Mapping, Optional

from sqlalchemy import (JSON, Column, DateTime, Integer, MetaData, String, Table, Text,
                        create_engine, insert, select, update)
from sqlalchemy.engine import Engine

from .common import utcnow

METADATA = MetaData()


def _audit_columns() -> list[Column]:
    return [Column("tenant_id", String(64), nullable=False, index=True),
            Column("created_at", DateTime(timezone=True), nullable=False),
            Column("updated_at", DateTime(timezone=True), nullable=False),
            Column("created_by", String(160), nullable=False)]


SCREENING_REQUESTS = Table(
    "cm_screening_requests", METADATA,
    Column("request_id", String(64), primary_key=True),
    Column("case_id", String(64), nullable=False, index=True),
    Column("subjects", JSON, nullable=False),          # [{kind, id, name, depth}]
    Column("lists", JSON, nullable=False),             # requested lists
    Column("lists_not_covered", JSON, nullable=False),  # asked for, not offered by the provider
    Column("provider", String(64), nullable=False),
    Column("response_sha256", String(64), nullable=False),
    Column("requested_by", String(160), nullable=False),
    *_audit_columns(),
)

SCREENING_HITS = Table(
    "cm_screening_hits", METADATA,
    Column("hit_id", String(64), primary_key=True),
    Column("request_id", String(64), nullable=False, index=True),
    Column("case_id", String(64), nullable=False, index=True),
    Column("subject_kind", String(32), nullable=False),   # customer | counterparty
    Column("subject_id", String(128), nullable=False),
    Column("subject_name", Text, nullable=False),
    Column("list_name", String(64), nullable=False),       # sanctions | pep | adverse_media
    Column("provider_list", String(64), nullable=False),
    Column("provider_record_id", String(128), nullable=False),
    Column("matched_name", Text, nullable=False),
    Column("match_score", Integer, nullable=False),        # 0..100
    Column("strength", String(16), nullable=False),        # hit | weak
    Column("match_fields", JSON, nullable=False),
    Column("provider_record", JSON, nullable=False),
    Column("disposition", String(16), nullable=False),     # unreviewed|true_match|possible|false_match
    Column("disposition_reason", Text),
    Column("dispositioned_by", String(160)),
    Column("dispositioned_at", DateTime(timezone=True)),
    Column("carried_from_hit_id", String(64)),
    Column("superseded", Integer, nullable=False, default=0),
    *_audit_columns(),
)

NARRATIVE_VERSIONS = Table(
    "cm_narrative_versions", METADATA,
    Column("narrative_id", String(64), primary_key=True),
    Column("case_id", String(64), nullable=False, index=True),
    Column("version", Integer, nullable=False),
    Column("body", Text, nullable=False),               # markdown with [n] markers
    Column("sentences", JSON, nullable=False),          # [{text, refs, citations, supported, why}]
    Column("citations", JSON, nullable=False),          # [{n, source_type, source_id, excerpt}]
    Column("produced_by", String(160), nullable=False),  # agent:<role> | user:<id>
    Column("model_id", String(160)),
    Column("prompt_hash", String(64)),
    Column("unsupported_sentences", Integer, nullable=False),
    Column("removed_citations", JSON, nullable=False),
    Column("status", String(24), nullable=False),        # ai_draft_unreviewed | edited | accepted
    Column("based_on", Integer),
    Column("edited_by", JSON, nullable=False),           # every person who edited the chain
    Column("accepted_by", String(160)),
    Column("accepted_at", DateTime(timezone=True)),
    *_audit_columns(),
)


def create_tables(engine: Engine) -> None:
    METADATA.create_all(engine)


def memory_engine() -> Engine:
    from sqlalchemy.pool import StaticPool

    return create_engine("sqlite+pysqlite:///:memory:", future=True,
                         connect_args={"check_same_thread": False}, poolclass=StaticPool)


class InvestigatorStore:
    def __init__(self, engine: Engine, tenant_id: str = "tenant-sample"):
        self.engine = engine
        self.tenant_id = tenant_id
        create_tables(engine)

    def _stamp(self, by: str) -> dict[str, Any]:
        now = utcnow()
        return {"tenant_id": self.tenant_id, "created_at": now, "updated_at": now,
                "created_by": by}

    # -- screening -----------------------------------------------------------------------------
    def add_request(self, row: Mapping[str, Any], hits: list[Mapping[str, Any]]) -> None:
        with self.engine.begin() as c:
            c.execute(insert(SCREENING_REQUESTS).values(**row, **self._stamp(row["requested_by"])))
            for h in hits:
                c.execute(insert(SCREENING_HITS).values(**h, **self._stamp(row["requested_by"])))

    def requests(self, case_id: str) -> list[dict[str, Any]]:
        with self.engine.connect() as c:
            rows = c.execute(select(SCREENING_REQUESTS).where(
                SCREENING_REQUESTS.c.case_id == case_id,
                SCREENING_REQUESTS.c.tenant_id == self.tenant_id)
                .order_by(SCREENING_REQUESTS.c.created_at, SCREENING_REQUESTS.c.request_id))
            return [dict(r._mapping) for r in rows]

    def hits(self, case_id: str, *, current_only: bool = True) -> list[dict[str, Any]]:
        q = select(SCREENING_HITS).where(SCREENING_HITS.c.case_id == case_id,
                                         SCREENING_HITS.c.tenant_id == self.tenant_id)
        if current_only:
            q = q.where(SCREENING_HITS.c.superseded == 0)
        with self.engine.connect() as c:
            rows = c.execute(q.order_by(SCREENING_HITS.c.hit_id))
            return [dict(r._mapping) for r in rows]

    def hit(self, hit_id: str) -> Optional[dict[str, Any]]:
        with self.engine.connect() as c:
            r = c.execute(select(SCREENING_HITS).where(
                SCREENING_HITS.c.hit_id == hit_id,
                SCREENING_HITS.c.tenant_id == self.tenant_id)).first()
            return dict(r._mapping) if r else None

    def supersede_hits(self, case_id: str) -> None:
        with self.engine.begin() as c:
            c.execute(update(SCREENING_HITS).where(
                SCREENING_HITS.c.case_id == case_id,
                SCREENING_HITS.c.tenant_id == self.tenant_id).values(
                    superseded=1, updated_at=utcnow()))

    def set_disposition(self, hit_id: str, **values: Any) -> None:
        with self.engine.begin() as c:
            c.execute(update(SCREENING_HITS).where(
                SCREENING_HITS.c.hit_id == hit_id,
                SCREENING_HITS.c.tenant_id == self.tenant_id).values(
                    **values, updated_at=utcnow()))

    # -- narratives ----------------------------------------------------------------------------
    def add_version(self, row: Mapping[str, Any]) -> dict[str, Any]:
        with self.engine.begin() as c:
            c.execute(insert(NARRATIVE_VERSIONS).values(**row, **self._stamp(row["produced_by"])))
        return self.version(row["case_id"], row["version"]) or {}

    def versions(self, case_id: str) -> list[dict[str, Any]]:
        with self.engine.connect() as c:
            rows = c.execute(select(NARRATIVE_VERSIONS).where(
                NARRATIVE_VERSIONS.c.case_id == case_id,
                NARRATIVE_VERSIONS.c.tenant_id == self.tenant_id)
                .order_by(NARRATIVE_VERSIONS.c.version))
            return [dict(r._mapping) for r in rows]

    def version(self, case_id: str, version: int) -> Optional[dict[str, Any]]:
        with self.engine.connect() as c:
            r = c.execute(select(NARRATIVE_VERSIONS).where(
                NARRATIVE_VERSIONS.c.case_id == case_id,
                NARRATIVE_VERSIONS.c.version == version,
                NARRATIVE_VERSIONS.c.tenant_id == self.tenant_id)).first()
            return dict(r._mapping) if r else None

    def mark_accepted(self, case_id: str, version: int, by: str) -> None:
        with self.engine.begin() as c:
            c.execute(update(NARRATIVE_VERSIONS).where(
                NARRATIVE_VERSIONS.c.case_id == case_id,
                NARRATIVE_VERSIONS.c.version == version,
                NARRATIVE_VERSIONS.c.tenant_id == self.tenant_id).values(
                    status="accepted", accepted_by=by, accepted_at=utcnow(),
                    updated_at=utcnow()))


def canonical_sha256(value: Any) -> str:
    import hashlib

    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


__all__ = ["InvestigatorStore", "METADATA", "NARRATIVE_VERSIONS", "SCREENING_HITS",
           "SCREENING_REQUESTS", "canonical_sha256", "create_tables", "memory_engine"]
