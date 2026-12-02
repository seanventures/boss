"""The step log's "model_routing.create_embeddings cannot run inside a written database
transaction" (laptop chain, 2026-12-01): building the org's embedder resolves its stored key, and
that resolution appends one secret_access_events row on the caller's connection — which alone
marked the transaction written, so every governed embedding call warned. An append-only audit
row is not a held write; any other write still is."""
from __future__ import annotations

import inspect

from boss_engine import db
from boss_engine.services import secret_access_log


class _Conn:
    pass


def _written_after(statement: str) -> bool:
    conn = _Conn()
    token = db._OPEN_TX_STACK.set((db._TxFrame(connection=conn),))
    try:
        db._on_before_cursor_execute(conn, None, statement, {}, None, False)
        return db.in_written_transaction()
    finally:
        db._OPEN_TX_STACK.reset(token)


def test_the_secret_access_audit_row_does_not_mark_the_transaction_written():
    src = inspect.getsource(secret_access_log.record_access)
    insert = src[src.index('"INSERT INTO secret_access_events'):].split('"')[1]
    assert _written_after(insert + " (id) VALUES (:id)") is False
    assert _written_after("  insert into secret_access_events (id) values ('x')") is False


def test_every_other_write_still_marks_it():
    for statement in ("INSERT INTO kg_nodes (id) VALUES (:i)",
                      "UPDATE secret_refs SET status = 'revoked'",
                      "DELETE FROM secret_access_events",
                      "SELECT 1 FROM budgets FOR UPDATE",
                      "WITH x AS (INSERT INTO secret_refs (id) VALUES (1) RETURNING id) "
                      "INSERT INTO secret_access_events SELECT * FROM x"):
        assert _written_after(statement) is True, statement


def test_the_guard_stays_silent_for_a_model_call_after_a_key_read(caplog):
    conn = _Conn()
    token = db._OPEN_TX_STACK.set((db._TxFrame(connection=conn),))
    try:
        db._on_before_cursor_execute(conn, None, "INSERT INTO secret_access_events (id) VALUES "
                                     "(:id)", {}, None, False)
        with caplog.at_level("WARNING", logger="boss.db"):
            db.assert_not_in_written_tx("model_routing.create_embeddings")
        assert "cannot run inside a written database transaction" not in caplog.text
    finally:
        db._OPEN_TX_STACK.reset(token)
