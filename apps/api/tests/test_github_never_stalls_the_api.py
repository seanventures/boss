"""GitHub never holds the API up (API-wide stalls, release 1.4.0, 2026-12-09).

The laptop's console froze for ~15 s at a time: every request in flight, `/v1/identity/me`
among them (35-160 ms alone, 9-14 s in the stall), finished together. The API's log held a
steady stream of "github_app.POST cannot run inside a written database transaction" (8-16 a
minute) and, every ten minutes, bursts of "github_app.DELETE ..." up to 33 in a row (00:43:26-37,
eleven seconds, one caller). What made them, all inside a database transaction on an API thread:

  * every `control_plane_token` call minted a NEW installation token (a POST to GitHub): the
    worker tick's change sets, the advancer's CI and merge looks and the console's own reads all
    asked for the same few repositories, again and again;
  * each mint revoked, in the caller's thread, every token minted ten minutes earlier, one
    DELETE after another;
  * the console's work list (GET /v1/projects/{p}/work, the work story, the build cockpit)
    walked up to 25 open pull requests one after another — two mints and a read each — and,
    because its once-a-minute throttle was written only after the ask came back, every tab and
    every server render walked all of them at the same time, each holding its own database
    connection (and an API thread) for the whole walk. The pool and the threads ran out, and
    everything else — identity/me — queued behind GitHub.

These hold, on a real database through the real app:

  * a console burst while GitHub is slow: identity/me answers in its own time, the work reads
    ask each pull request once between them and within their budget;
  * a control-plane token is reused for the same repository and permissions, not minted per call;
  * a mint never revokes in its caller's thread: the due tokens go on a thread of their own.
"""
from __future__ import annotations

import json
import statistics
import threading
import time
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app import main
from apps.api.tests import console_burst
from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.identity import github_app, github_setup
from boss_engine.services import ci_gate, pr_merge

#: What one GitHub request took from the laptop (the DELETE bursts: ~0.33 s apart).
GITHUB_SECONDS = 0.3
OPEN_PULL_REQUESTS = 12
CONSOLE_READS = 20         # four tabs x (server render + client read) and the hidden areas: past the pool
IDENTITY_READS = 30


class _SlowGitHub:
    """GitHub at the laptop's latency: a token mint, a revocation and a pull request read each
    take GITHUB_SECONDS. Counts what was asked."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.mints = 0
        self.revocations: list[str] = []
        self.reads = 0

    def mint(self, repos, permissions, *, db):  # noqa: ANN001
        time.sleep(GITHUB_SECONDS)
        with self.lock:
            self.mints += 1
            n = self.mints
        return github_app.InstallationToken(token=f"ghs_test_{uuid.uuid4().hex}{n}",
                                            repositories=tuple(repos),
                                            permissions=dict(permissions))

    def revoke(self, token: str) -> bool:
        time.sleep(GITHUB_SECONDS)
        with self.lock:
            self.revocations.append(threading.current_thread().name)
        return True


@pytest.fixture()
def slow_github(monkeypatch):
    gh = _SlowGitHub()
    monkeypatch.setattr(github_setup, "app_config",
                        lambda db, org_id=None: {"source": "setup", "app_id": "1",
                                                 "installation_id": "7", "slug": "boss"})
    monkeypatch.setattr(github_setup, "app_ready", lambda db, org_id=None: True)
    monkeypatch.setattr(github_setup, "control_plane_permissions",
                        lambda db, full: dict(github_setup.CONTROL_PLANE_PERMISSIONS))
    monkeypatch.setattr(github_app, "mint_installation_token", gh.mint)
    monkeypatch.setattr(github_app, "revoke_installation_token", gh.revoke)
    monkeypatch.setattr(github_setup, "_UNSCOPED", [])
    monkeypatch.setattr(github_setup, "_REUSABLE", {}, raising=False)
    from boss_engine import shared_state

    shared_state.forget_prefix(pr_merge._ASK_KEY)  # noqa: SLF001

    class _Reader:
        def pull_request(self, number):  # noqa: ANN001
            time.sleep(GITHUB_SECONDS)
            with gh.lock:
                gh.reads += 1
            return {"number": number, "state": "open", "merged": False}

    def reader_for_project(connection, settings, project_id, repository=None):  # noqa: ANN001
        # What the real one does before it reads: the token for the repository, twice
        # (github_access_for, then ci_token), each through control_plane_token.
        github_setup.control_plane_token(connection, "acme", "shop")
        github_setup.control_plane_token(connection, "acme", "shop")
        return _Reader()

    monkeypatch.setattr(ci_gate, "reader_for_project", reader_for_project)
    return gh


def _open_merge_questions(engine, project_id: str, count: int) -> None:
    with engine.begin() as c:
        for i in range(count):
            crun, dec = f"crun_{uuid.uuid4().hex[:12]}", f"dec_{uuid.uuid4().hex[:12]}"
            url = f"https://github.com/acme/shop/pull/{100 + i}"
            c.execute(text(
                "INSERT INTO code_task_runs (id, project_id, title, status, spec, state, "
                "finalize_ctx, pull_request_url, pull_request_number, decision_id) VALUES "
                "(:i, :p, 'Change', 'completed', '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, :u, :n, :d)"),
                {"i": crun, "p": project_id, "u": url, "n": 100 + i, "d": dec})
            c.execute(text(
                "INSERT INTO decisions (id, project_id, question, recommendation, options, "
                "risk_tier, status) VALUES (:i, :p, 'Merge?', CAST(:r AS JSONB), '[]'::jsonb, 2, "
                "'pending')"),
                {"i": dec, "p": project_id, "r": json.dumps(
                    {"action": "review_pull_request", "pull_request_url": url, "run_id": crun})})


def _burst(client: TestClient, project_id: str) -> tuple[list[float], list[float], list[int]]:
    """CONSOLE_READS work reads at once, and IDENTITY_READS identity/me reads started 0.2 s
    into them (as a page's header reads who you are while its lists load)."""
    work: list[float] = []
    me: list[float] = []
    statuses: list[int] = []
    lock = threading.Lock()

    def get(path: str, into: list[float]) -> None:
        started = time.perf_counter()
        r = client.get(path)
        took = time.perf_counter() - started
        with lock:
            into.append(took)
            statuses.append(r.status_code)

    threads = [threading.Thread(target=get, args=(f"/v1/projects/{project_id}/work", work))
               for _ in range(CONSOLE_READS)]
    for t in threads:
        t.start()
    time.sleep(0.2)
    later = [threading.Thread(target=get, args=("/v1/identity/me", me))
             for _ in range(IDENTITY_READS)]
    for t in later:
        t.start()
    for t in threads + later:
        t.join(120)
    return work, me, statuses


def test_identity_answers_in_its_own_time_while_the_work_reads_ask_github(engine, slow_github):
    world = IdentityWorld.create(engine)
    owner = world.person("stall-owner")
    world.bind(owner, "owner")
    ctx = world.ctx(owner)
    client = TestClient(main.app, raise_server_exceptions=False)
    with world.acting_as(ctx):
        slug = f"stall-{uuid.uuid4().hex[:6]}"
        made = client.post("/v1/projects", json={"name": "Stall", "slug": slug})
        assert made.status_code == 201, made.text
        _open_merge_questions(engine, slug, OPEN_PULL_REQUESTS)
        console_burst._act_as(ctx, "enforce")
        # identity/me alone, warmed: its own time.
        client.get("/v1/identity/me")
        alone = []
        for _ in range(5):
            started = time.perf_counter()
            assert client.get("/v1/identity/me").status_code == 200
            alone.append(time.perf_counter() - started)

        work, me, statuses = _burst(client, slug)

    floor = statistics.median(alone)
    print(f"\nidentity/me alone p50={floor * 1000:.0f} ms; in the burst "
          f"p50={statistics.median(me) * 1000:.0f} max={max(me) * 1000:.0f} ms; work reads "
          f"max={max(work) * 1000:.0f} ms; GitHub: mints={slow_github.mints} "
          f"pr_reads={slow_github.reads}")
    assert set(statuses) == {200}, statuses
    # Each open pull request is asked ONCE between all the reads of the burst (claimed before
    # it is asked), and the repository's token is reused instead of minted per call.
    assert slow_github.reads <= OPEN_PULL_REQUESTS
    assert slow_github.mints <= CONSOLE_READS   # a cold start: one per reader at most, then reused
    # A work read asks GitHub within its budget and then draws from the record.
    budget = getattr(pr_merge, "_ASK_BUDGET_SECONDS", 0.0) + 3 * GITHUB_SECONDS + 1.5
    assert max(work) < budget, (max(work), budget)
    # identity/me never waits for GitHub: no read of it took as long as one walk of the list
    # used to (OPEN_PULL_REQUESTS x three GitHub requests).
    assert max(me) < 2.0, sorted(me)[-5:]


def test_a_control_plane_token_is_reused_for_the_same_repository(slow_github):
    first = github_setup.control_plane_token(None, "acme", "shop")
    again = github_setup.control_plane_token(None, "acme", "shop")
    other = github_setup.control_plane_token(None, "acme", "web")
    assert first == again and other != first
    assert slow_github.mints == 2


def test_a_reused_token_always_has_half_its_life_left(slow_github, monkeypatch):
    """Measured on the monotonic clock: a wall-clock jump never stretches or shrinks it."""
    clock = [1_000_000.0]
    monkeypatch.setattr(github_setup, "_monotonic", lambda: clock[0])
    first = github_setup.control_plane_token(None, "acme", "shop")
    clock[0] += github_setup.reuse_seconds() - 1
    assert github_setup.control_plane_token(None, "acme", "shop") == first
    clock[0] += 2
    assert github_setup.control_plane_token(None, "acme", "shop") != first
    assert slow_github.mints == 2


def test_a_run_never_shares_a_token(slow_github, monkeypatch):
    monkeypatch.setattr(github_app, "_RUN_TOKENS", {})
    github_setup.control_plane_token(None, "acme", "shop")
    github_setup.bind_control_plane_run("run_a")
    try:
        github_setup.control_plane_token(None, "acme", "shop")
    finally:
        github_setup.unbind_control_plane_run("run_a")
    assert slow_github.mints == 2
    assert len(github_app._RUN_TOKENS["run_a"]) == 1


def test_a_mint_never_revokes_in_its_callers_thread(slow_github, monkeypatch):
    due = time.time() - github_setup.CONTROL_PLANE_TTL_SECONDS - 5
    monkeypatch.setattr(github_setup, "_UNSCOPED", [(due, f"ghs_due_{i}") for i in range(20)])
    started = time.perf_counter()
    github_setup.control_plane_token(None, "acme", "shop")
    took = time.perf_counter() - started
    # One mint, not one mint and twenty revocations (6 s at the laptop's latency).
    assert took < 4 * GITHUB_SECONDS, took
    deadline = time.monotonic() + 20
    while len(slow_github.revocations) < 20 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert len(slow_github.revocations) == 20
    assert set(slow_github.revocations) == {"github-token-revoke"}
    assert [t for _at, t in github_setup._UNSCOPED if t.startswith("ghs_due_")] == []


def test_a_revoker_that_cannot_start_never_stops_the_next_one(slow_github, monkeypatch):
    class _NoThread:
        def __init__(self, *a, **k):  # noqa: ANN002, ANN003
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(github_setup, "_revoker_running", False)
    monkeypatch.setattr(github_setup.threading, "Thread", _NoThread)
    github_setup._revoke_due_in_background()
    assert github_setup._revoker_running is False


def test_a_github_that_hangs_costs_a_console_read_its_bound_not_more(engine, slow_github,
                                                                     monkeypatch):
    """The walk's budget bounds how many asks a read starts; each ask is bounded too, and runs
    off the read's own database connection, so a hung GitHub never holds the read (or the
    pool) for the HTTP clients' 10 s and more."""
    release = threading.Event()

    class _HungReader:
        def pull_request(self, number):  # noqa: ANN001
            release.wait(60)
            return {}

    monkeypatch.setattr(ci_gate, "reader_for_project",
                        lambda connection, settings, project_id, repository=None: _HungReader())
    world = IdentityWorld.create(engine)
    owner = world.person("hung-owner")
    world.bind(owner, "owner")
    ctx = world.ctx(owner)
    client = TestClient(main.app, raise_server_exceptions=False)
    try:
        with world.acting_as(ctx):
            slug = f"hung-{uuid.uuid4().hex[:6]}"
            made = client.post("/v1/projects", json={"name": "Hung", "slug": slug})
            assert made.status_code == 201, made.text
            _open_merge_questions(engine, slug, 3)
            console_burst._act_as(ctx, "enforce")
            started = time.perf_counter()
            r = client.get(f"/v1/projects/{slug}/work")
            took = time.perf_counter() - started
            me_started = time.perf_counter()
            assert client.get("/v1/identity/me").status_code == 200
            me_took = time.perf_counter() - me_started
    finally:
        release.set()
    assert r.status_code == 200, r.text
    bound = pr_merge._ASK_TIMEOUT_SECONDS + 1.5
    assert took < bound, (took, bound)
    assert me_took < 1.0, me_took
