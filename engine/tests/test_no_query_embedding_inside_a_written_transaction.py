"""NO MODEL CALL ON THE PULL REQUEST'S WRITE (laptop, 2026-12-02): #437 excused the key-read audit
row, yet every pull request still logged "model_routing.create_embeddings cannot run inside a
written database transaction": the PR's knowledge capture (runtime.remember_written_files) quotes
precedent right after recording the change, and that lookup embedded its query on the written
connection. Inside `words_only()` a lookup on a written transaction ranks on words and makes no
model call; everywhere else it keeps its meaning half."""
import inspect
import logging

from sqlalchemy import create_engine, text

from boss_engine import db
from boss_engine.services.knowledge import embeddings, learning_context, runtime, service, view


class Embedder:
    model_id = "m"

    def __init__(self):
        self.calls = 0

    def embed(self, texts):
        self.calls += 1
        return [[0.1, 0.2] for _ in texts]


def test_a_words_only_lookup_on_a_written_transaction_calls_no_model(caplog):
    eng = create_engine("sqlite://")
    with db.begin(eng) as conn:
        conn.execute(text("CREATE TABLE t(x int)"))
        conn.execute(text("INSERT INTO t VALUES (1)"))
        emb = Embedder()
        assert embeddings.meaning_refused_here() is None          # not asked: meaning stays
        with embeddings.words_only(), caplog.at_level(logging.WARNING, logger="boss.db"):
            assert embeddings.meaning_refused_here() == embeddings.WRITTEN_TX_REASON
            assert learning_context._learned_vectors(conn, "p", ["fix"], "q", emb) == []
        assert emb.calls == 0
        assert "cannot run inside a written database transaction" not in caplog.text
        assert embeddings.meaning_refused_here() is None


def test_words_only_outside_a_write_keeps_the_meaning_half():
    eng = create_engine("sqlite://")
    with db.begin(eng), embeddings.words_only():
        assert embeddings.meaning_refused_here() is None


def test_the_pr_capture_quotes_precedent_by_words_and_every_lookup_asks():
    src = inspect.getsource(runtime._remember_written_files)
    assert "with words_only():" in src
    assert src.index("with words_only():") < src.index("service.precedent(")
    for fn in (service.KnowledgeService.search, view, learning_context._learned_vectors):
        assert "meaning_refused_here()" in inspect.getsource(fn), fn
