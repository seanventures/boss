"""Background indexing never starves the console (services/knowledge/repo_index.py).

On an 8 GB laptop install the Projects page took about a minute to load right after an upgrade:
20 `knowledge.repository.index` jobs rewrote every repository's code graph at once (2.27M rows
in kg_edges, `INSERT INTO kg_edges` transactions idle in transaction, Postgres at ~140% CPU) and
every console request queued behind them. The API answers in 0.1 s when indexing is idle.

The causes, each held here against a real database and a real git repository:

* the shallow checkout lived in the API container, so an upgrade lost it; with no previous commit
  to diff against, every repository whose head had moved was indexed WHOLE. It is now indexed
  incrementally from the graph's own per-file content hashes, and an unmoved one not at all;
* nothing capped how many ran at once: admission control now holds the rest due, by host size;
* a whole-tree index was one transaction for the whole run: it now commits after every batch
  and pauses between batches, on a session with statement and idle-in-transaction limits;
* measured: console reads beside a whole-tree index keep their p95 under budget.
"""
from __future__ import annotations

import os
import shutil
import statistics
import subprocess
import textwrap
import threading
import time
import uuid
from pathlib import Path

import pytest
from boss_engine.config import get_settings
from boss_engine.db import ensure_schema
from boss_engine.services.jobs import JobLeaseService
from boss_engine.services.knowledge import repo_index
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

#: Console reads beside a running index: p95 budget (ms), BOSS_KG_FAIR_P95_MS to tune on a
#: slower CI host on purpose, never to make a run pass.
READ_P95_BUDGET_MS = float(os.environ.get("BOSS_KG_FAIR_P95_MS") or 500)


def _database_url() -> str:
    return os.environ.get("BOSS_KG_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL") or ""


@pytest.fixture(scope="module")
def pg_engine():
    url = _database_url()
    name = url.rsplit("/", 1)[-1].split("?", 1)[0].lower()
    if not url or not any(marker in name for marker in ("test", "testing", "ci", "scratch", "tmp")):
        pytest.skip("BOSS_KG_TEST_DATABASE_URL must name a disposable database")
    engine = create_engine(url, future=True)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        pytest.skip(f"disposable postgres is not reachable: {exc.__class__.__name__}")
    ensure_schema(engine)
    return engine


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}).stdout.strip()


def _write(root: Path, files: dict) -> None:
    for path, body in files.items():
        target = root / path
        if body is None:
            target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(textwrap.dedent(body).lstrip())


def _commit(root: Path, files: dict, message: str) -> str:
    _write(root, files)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", message)
    return _git(root, "rev-parse", "HEAD")


def _synthetic(modules: int) -> dict:
    """A Python tree where each module calls into the one before it."""
    files = {}
    for i in range(modules):
        prev = f"from pkg.m{i - 1} import f{i - 1}\n\n" if i else ""
        call = f"f{i - 1}(x)" if i else "x"
        files[f"pkg/m{i}.py"] = (f"{prev}def f{i}(x):\n    return {call}\n\n\n"
                                 f"class C{i}:\n    def run(self, x):\n        return f{i}(x)\n")
    return files


@pytest.fixture()
def world(pg_engine, tmp_path):
    tag = uuid.uuid4().hex[:8]
    org, ws, pid = f"org_kf{tag}", f"ws_kf{tag}", f"proj_kf{tag}"
    with pg_engine.begin() as c:
        c.execute(text("INSERT INTO orgs (id, name) VALUES (:o, 'KF')"), {"o": org})
        c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:w, :o, 'KF')"), {"w": ws, "o": org})
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) VALUES (:p, :w, :p, :p)"),
                  {"p": pid, "w": ws})
        c.execute(text("INSERT INTO github_connections (id, project_id, connection_label, auth_method, "
                       "credential_ref, status, created_by) VALUES (:c, :p, 'token', 'personal_access_token', "
                       "'secret:none', 'active', 'test')"), {"c": f"ghconn_{tag}", "p": pid})
    settings = get_settings().model_copy(update={"kg_index_dir": str(tmp_path / "work"), "kg_repo_index": 1,
                                                 "kg_index_concurrency": 10_000})
    return {"tag": tag, "project": pid, "connection": f"ghconn_{tag}", "settings": settings,
            "work": tmp_path / "work"}


def _register(engine, world, full_name="bank/core", branch="main", role="primary") -> str:
    bid = f"ghrepo_{world['tag']}_{full_name.replace('/', '_')}"
    owner, name = full_name.split("/")
    with engine.begin() as c:
        c.execute(text("INSERT INTO github_repository_bindings (id, project_id, connection_id, owner, name, "
                       "full_name, default_branch, role, created_by) VALUES (:i, :p, :c, :o, :n, :f, :b, :r, 'test')"),
                  {"i": bid, "p": world["project"], "c": world["connection"], "o": owner, "n": name,
                   "f": full_name, "b": branch, "r": role})
    return bid


def _row(engine, world, bid) -> dict:
    with engine.begin() as c:
        return dict(c.execute(text("SELECT * FROM kg_repo_index WHERE project_id = :p AND binding_id = :b"),
                              {"p": world["project"], "b": bid}).mappings().one())


def _run_job(engine, world, remote: Path) -> dict:
    jobs = JobLeaseService(world["settings"])
    with engine.begin() as c:
        job = c.execute(text("SELECT id FROM jobs WHERE project_id = :p AND kind = :k AND status = 'queued' "
                             "ORDER BY created_at LIMIT 1"), {"p": world["project"], "k": repo_index.JOB_KIND}).scalar()
        assert job, "no queued index job"
        leased = jobs.lease_owned_job(c, project_id=world["project"], job_id=job, worker_id="wrk_test",
                                      lease_ttl_seconds=600)

    def checkout(*, project_id, repo, branch, dest, timeout):
        # file:// so the clone is really one commit deep, as GitHub's is (a local path ignores --depth).
        return repo_index.fetch_branch(remote.as_uri(), branch, dest, timeout=timeout)

    out = repo_index.execute_job(engine, world["settings"], job_id=job, worker_id="wrk_test",
                                 lease_token=leased["lease_token"], checkout=checkout, inline=True)
    with engine.begin() as c:
        jobs.complete(c, "wrk_test", job, leased["lease_token"], out)
    return out


@pytest.fixture()
def remote(tmp_path):
    root = tmp_path / "origin"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _write(root, _synthetic(40))
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "first")
    return root


def test_an_upgrade_that_loses_the_checkout_does_not_reindex_the_whole_tree(pg_engine, world, remote):
    """The upgrade recreates the API container and the checkout with it. An unmoved head is not
    indexed at all; a head moved by two files is indexed incrementally, from the graph's hashes."""
    bid = _register(pg_engine, world)
    repo_index.enqueue_due(pg_engine, world["settings"], project_id=world["project"])
    assert _run_job(pg_engine, world, remote)["mode"] == "full"
    assert _row(pg_engine, world, bid)["files"] == 40

    # The upgrade: the checkout is gone, nothing moved. The recheck finds nothing to do.
    shutil.rmtree(world["work"])
    with pg_engine.begin() as c:
        repo_index.request(c, world["settings"], project_id=world["project"], actor="usr_x")
    out = _run_job(pg_engine, world, remote)
    assert out["mode"] == "unchanged", out

    # Gone again, and this time the branch moved: one file changed, one deleted.
    shutil.rmtree(world["work"])
    _commit(remote, {"pkg/m3.py": "def f3(x):\n    return helper(x)\n\n\ndef helper(x):\n    return x\n",
                     "pkg/m39.py": None}, "second")
    with pg_engine.begin() as c:
        repo_index.request(c, world["settings"], project_id=world["project"], actor="usr_x")
    out = _run_job(pg_engine, world, remote)
    assert out["status"] == "succeeded" and out["mode"] == "incremental", out
    row = _row(pg_engine, world, bid)
    assert row["last_run"]["by"] == "content" and row["last_run"]["changed"] == 1
    assert row["last_run"]["deleted"] == 1 and row["files"] == 39
    with pg_engine.begin() as c:
        names = set(c.execute(text("SELECT name FROM kg_nodes WHERE project_id = :p AND kind = 'symbol' "
                                   "AND valid_to IS NULL"), {"p": world["project"]}).scalars().all())
    assert "helper" in names and "f39" not in names and "f38" in names


def test_admission_control_runs_the_host_s_share_and_holds_the_rest_due(pg_engine, world):
    """Twenty repositories due at once on an 8 GB host: one index runs, the rest wait their turn."""
    with pg_engine.begin() as c:
        live = c.execute(text("SELECT count(*) FROM jobs WHERE kind = :k AND status = ANY(:l)"),
                         {"k": repo_index.JOB_KIND, "l": list(repo_index._LIVE_JOB)}).scalar()
    settings = world["settings"].model_copy(update={"kg_index_concurrency": int(live) + 1})
    bids = [_register(pg_engine, world, full_name=f"bank/r{i}", role="primary" if i == 0 else "source")
            for i in range(3)]
    first = repo_index.enqueue_due(pg_engine, settings, project_id=world["project"])
    assert first["queued"] == 1 and first["held"] == 2
    assert repo_index.enqueue_due(pg_engine, settings, project_id=world["project"])["queued"] == 0
    assert sum(1 for b in bids if _row(pg_engine, world, b)["due"]) == 2

    # Asked for by a person while the slot is taken: said in words, first in line after.
    with pg_engine.begin() as c:
        asked = repo_index.request(c, settings, project_id=world["project"], actor="usr_x", repository="bank/r2")
    assert asked["queued"] == [] and (asked["waiting"] == ["bank/r2"] or asked["in_flight"] == ["bank/r2"])
    assert "at a time" in asked["message"] or asked["in_flight"]
    with pg_engine.begin() as c:
        c.execute(text("UPDATE jobs SET status = 'succeeded' WHERE project_id = :p AND kind = :k"),
                  {"p": world["project"], "k": repo_index.JOB_KIND})
    again = repo_index.enqueue_due(pg_engine, settings, project_id=world["project"])
    assert again["queued"] == 1
    if asked["waiting"]:
        assert not _row(pg_engine, world, bids[2])["due"], "the requested repository goes first"


def test_the_host_s_size_sets_how_many_indexes_run_at_once():
    assert repo_index.host_concurrency(7.7 * 1024) == 1
    assert repo_index.host_concurrency(16 * 1024) == 2
    assert repo_index.host_concurrency(64 * 1024) == 3
    assert repo_index.host_concurrency(0) == 1          # unknown: the cautious share


def test_console_reads_keep_their_p95_beside_a_whole_tree_index(pg_engine, world, tmp_path):
    """The measurement: a whole-tree index of a tree large enough for several write batches, and
    console reads (the Projects page's: the project list and the repository index status) from a
    separate pool the whole time. The reads' p95 stays under budget, and no indexer transaction
    spans the run (it commits after every batch)."""
    root = tmp_path / "big"
    _write(root, _synthetic(1700))
    limits = repo_index.Limits.from_settings(world["settings"])
    reads_engine = create_engine(_database_url(), future=True, pool_size=2, max_overflow=0)
    done = threading.Event()
    latencies: list[float] = []
    xact_ages: list[float] = []
    errors: list[str] = []
    result: dict = {}

    def index():
        try:
            result.update(repo_index.index_tree(pg_engine, project_id=world["project"], repo="bank/big",
                                                root=root, limits=limits))
        except Exception as error:  # noqa: BLE001 — the assertion reports it
            errors.append(repr(error))
        finally:
            done.set()

    def read_once(c):
        c.execute(text("SELECT id, name FROM projects ORDER BY name LIMIT 50")).all()
        repo_index.status(c, world["project"])

    with reads_engine.connect() as c:
        read_once(c)        # warm: the measured reads are the steady state, not the first plan
        c.rollback()
    worker = threading.Thread(target=index)
    worker.start()
    with reads_engine.connect() as c:
        while not done.is_set():
            started = time.perf_counter()
            read_once(c)
            c.rollback()
            latencies.append((time.perf_counter() - started) * 1000)
            ages = c.execute(text(
                "SELECT EXTRACT(EPOCH FROM now() - xact_start) FROM pg_stat_activity "
                "WHERE application_name = :a AND xact_start IS NOT NULL"),
                {"a": repo_index.APPLICATION_NAME}).scalars().all()
            c.rollback()
            xact_ages.extend(float(a) for a in ages)
            time.sleep(0.05)
    worker.join(timeout=600)
    reads_engine.dispose()
    assert not errors, errors
    assert result["mode"] == "full" and result["files"] == 1700, result
    assert len(latencies) >= 10, f"only {len(latencies)} reads during a {result['seconds']} s index"
    p95 = statistics.quantiles(latencies, n=20)[-1]
    print(f"kg-index beside console reads: {len(latencies)} reads, p50 {statistics.median(latencies):.0f} ms, "
          f"p95 {p95:.0f} ms; index {result['seconds']} s; longest indexer transaction seen "
          f"{max(xact_ages or [0]):.1f} s")
    assert p95 < READ_P95_BUDGET_MS, f"console reads p95 {p95:.0f} ms beside the index (budget {READ_P95_BUDGET_MS:.0f})"
    assert xact_ages, "the indexer's session was never seen: it is not named"
    assert max(xact_ages) < max(2.0, 0.6 * float(result["seconds"])), \
        f"an indexer transaction ran {max(xact_ages):.1f} s of a {result['seconds']} s index"
