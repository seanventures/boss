"""Embeddings for meaning-based search (BOSSAPP-622; operator decisions 2026-10-22).

The database image always has pgvector, so a stored embedding is searched through the HNSW
index (``PostgresKnowledgeStore.sync_vector_index``). The embedding model is its own slot,
Setup › Embedding model, one per org (embedding_slot.py):
``configured_embedder`` answers with that slot's
governed embedder when its check passed, or None and the reason in words, and retrieval then runs
on full text and the graph and says so in status.

Only distilled facts and node summaries are embedded (``EMBEDDED_KINDS``), never raw logs.
``embed_due`` is the background half: on the worker's knowledge tick it drops a project's vectors
of any other space (another model or dimension) and embeds what the current one lacks.
"""
from __future__ import annotations

import contextlib
import contextvars

from typing import Any, Protocol

from sqlalchemy import text
from sqlalchemy.engine import Connection

from .embedding_slot import NO_MODEL, UNCHECKED  # noqa: F401 — the reasons, in words

#: Rules (BOSSAPP-768) are embedded with the org's embedding model like any fact: a proposed rule
#: so review can find its near-duplicates by meaning, an approved one so a task finds it.
EMBEDDED_KINDS = ("fact", "decision", "incident", "runbook", "spec", "review_finding", "rule",
                  # what agents learn while they work (BOSSAPP-768 §4.3), under the same governed pass
                  "investigation", "test_failure", "fix", "workaround", "root_cause", "precedent",
                  # what a rulebook or regulation put in the graph (rulebook source G1): its
                  # documents and clauses, a bank's data-quality rules, their thresholds and the
                  # critical data elements they protect — so a question in other words finds them.
                  "document", "clause", "data_quality_rule", "dq_threshold", "cde")
#: Summaries embedded per project per tick: a few governed calls, never a burst.
BATCH = 64
#: Vectors written per transaction: each commit releases what the writes held.
WRITE_BATCH = 16


class Embedder(Protocol):
    model_id: str

    def embed(self, texts: list[str]) -> list[list[float]]: ...


def configured_embedder(connection: Connection, settings: Any, project_id: str) -> tuple[Embedder | None, str]:
    """The embedder this project's slot gives, or None and the reason in words."""
    from .embedding_slot import active_embedder

    return active_embedder(connection, settings, project_id)


def drop_other_spaces(connection: Connection, *, project_id: str, model_id: str) -> int:
    """Remove this project's vectors of every space but ``model_id``, in kg_embeddings and in
    the pgvector side table of each dimension: spaces never mix."""
    from .store import _vec_table

    dims = connection.execute(text(
        "SELECT DISTINCT dimensions FROM kg_embeddings WHERE project_id = :p AND model_id <> :m"),
        {"p": project_id, "m": model_id}).scalars().all()
    removed = connection.execute(text(
        "DELETE FROM kg_embeddings WHERE project_id = :p AND model_id <> :m"),
        {"p": project_id, "m": model_id}).rowcount or 0
    for dim in (int(d) for d in dims if 1 <= int(d) <= 2000):
        table = _vec_table(dim)
        if connection.execute(text("SELECT to_regclass(:t)"), {"t": table}).scalar():
            connection.execute(text(f"DELETE FROM {table} WHERE project_id = :p AND model_id <> :m"),
                               {"p": project_id, "m": model_id})
    return int(removed)


#: Said when a lookup ranks on words alone because it runs inside a write.
WRITTEN_TX_REASON = ("meaning-based search is off for this lookup: it runs inside a transaction "
                     "that has already written, and no model call is made while that holds locks")

_WORDS_ONLY: "contextvars.ContextVar[bool]" = contextvars.ContextVar("kg_words_only", default=False)


@contextlib.contextmanager
def words_only():
    """Knowledge lookups inside this block rank on words, links and recency, with NO model call.

    For a lookup made in the middle of a write: the pull request's own capture quotes precedent
    right after recording the change (knowledge.runtime.remember_written_files), on the PR's
    written transaction, and embedded its query there — holding the write's row locks across the
    embedding call ("model_routing.create_embeddings cannot run inside a written database
    transaction" on every PR, laptop 2026-12-02; #437 had only excused the key-read audit row)."""
    token = _WORDS_ONLY.set(True)
    try:
        yield
    finally:
        _WORDS_ONLY.reset(token)


def meaning_refused_here() -> str | None:
    """Why a knowledge lookup may not embed its query here, or None (it may): inside
    `words_only()` while its transaction has written."""
    if not _WORDS_ONLY.get():
        return None
    from ...db import in_written_transaction

    return WRITTEN_TX_REASON if in_written_transaction() else None


def embed_due(engine: Any, *, project_id: str | None = None, limit: int = BATCH) -> dict[str, int]:
    """Re-embed in the background, per project whose slot (its org's, or an older install's own
    row) passed its check: a new org slot is a new space for EVERY project of the org. One project's
    refusal (budget, a provider down) never holds the others back; nothing raises."""
    from ...config import get_settings
    from .embedding_slot import active_embedder, projects_with_a_slot
    from .store import PostgresKnowledgeStore

    from .. import projects_archive    # an archived project is not re-embedded

    out = {"projects": 0, "embedded": 0, "dropped": 0, "failed": 0}
    with engine.begin() as connection:
        projects = projects_archive.live_ids(
            connection, [project_id] if project_id else projects_with_a_slot(connection))
    settings = get_settings()
    store = PostgresKnowledgeStore()
    for pid in projects:
        try:
            # SHORT TRANSACTIONS, AND NONE OPEN WHILE THE MODEL IS CALLED. One transaction per
            # project held its locks across the embedder's network call and every write; search
            # ("Compare by words and by meaning") queued behind it for ~60 s.
            with engine.begin() as connection:
                embedder, _reason = active_embedder(connection, settings, pid)
                if embedder is None:
                    continue
                out["projects"] += 1
                out["dropped"] += drop_other_spaces(connection, project_id=pid, model_id=embedder.model_id)
                rows = pending_rows(connection, project_id=pid, model_id=embedder.model_id, limit=limit)
            if not rows:
                continue
            # The governed embedder reserves and settles its budget on the connection it was built
            # with, so the model call gets its own short transaction: it holds only the budget row,
            # never a lock on the graph's tables. Built on the closed connection above, every call
            # failed silently and left its reservation to expire into an approval card.
            with engine.begin() as connection:
                embedder, _reason = active_embedder(connection, settings, pid)
                if embedder is None:
                    continue
                vectors = embedder.embed([_embed_text(r) for r in rows])
            for start in range(0, len(rows), WRITE_BATCH):
                with engine.begin() as connection:
                    out["embedded"] += write_vectors(
                        connection, store, project_id=pid, model_id=embedder.model_id,
                        rows=rows[start:start + WRITE_BATCH], vectors=vectors[start:start + WRITE_BATCH])
        except Exception:  # noqa: BLE001 — retried on the next tick
            out["failed"] += 1
    return out


def _embed_text(row: Any) -> str:
    return f"{row['name']}\n{row['body']}"[:4000]


def pending_rows(connection: Connection, *, project_id: str, model_id: str, limit: int) -> list[dict]:
    """The open facts and summaries with no embedding for this model and content."""
    return [dict(r) for r in connection.execute(
        text(
            """
            SELECT n.id, n.name, n.body, n.content_hash FROM kg_nodes n
            WHERE n.project_id = :project_id AND n.kind = ANY(:kinds)
              AND (n.valid_to IS NULL OR n.valid_to > now()) AND n.content_hash IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM kg_embeddings e WHERE e.node_id = n.id
                                AND e.model_id = :model AND e.content_hash = n.content_hash)
            ORDER BY n.id LIMIT :n
            """
        ),
        {"project_id": project_id, "kinds": list(EMBEDDED_KINDS), "model": model_id, "n": limit},
    ).mappings().all()]


def write_vectors(connection: Connection, store: Any, *, project_id: str, model_id: str,
                  rows: list[dict], vectors: list[list[float]]) -> int:
    """Store the vectors; a node whose content changed since it was read is skipped (the next
    tick embeds its new content)."""
    written = 0
    for row, vector in zip(rows, vectors):
        try:
            with connection.begin_nested():
                store.upsert_embedding(connection, project_id=project_id, node_id=row["id"],
                                       model_id=model_id, embedding=list(vector),
                                       content_hash=row["content_hash"])
            written += 1
        except (ValueError, LookupError):
            continue
    return written


def embed_pending(
    connection: Connection, store: Any, *, project_id: str, embedder: Embedder, limit: int = 200
) -> int:
    """Embed the open facts and summaries that have no embedding for this model and content."""
    rows = pending_rows(connection, project_id=project_id, model_id=embedder.model_id, limit=limit)
    if not rows:
        return 0
    vectors = embedder.embed([_embed_text(r) for r in rows])
    for row, vector in zip(rows, vectors):
        store.upsert_embedding(connection, project_id=project_id, node_id=row["id"],
                               model_id=embedder.model_id, embedding=list(vector),
                               content_hash=row["content_hash"])
    return len(rows)
