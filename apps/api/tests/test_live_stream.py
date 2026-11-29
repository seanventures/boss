"""The transcript, step state, meeting state and a step's own output, pushed with their payload
(BOSSAPP-1510).

  * each source is announced on `boss_events` at commit (the triggers), with the run it belongs
    to — a turn filed only under its act included — and a rolled-back row never is;
  * a stream gets a live source only when it asks, and a transcript or an output stream only for
    the runs it names (never project-wide): an events-only stream never reads a transcript row;
  * the payload is the polling read's projection: the tool log's clipped, credential-redacted
    argument and output, never a prompt's body; an event's large data is clipped;
  * every row is authorized per viewer at its own project for its OWN read permission: a viewer
    of one project never sees another's transcript, and activity:read alone is not code_task:read;
  * Last-Event-ID (a cursor over events, turns and output) resumes each from where it was;
  * a step's writable (over BOSSAPP-1541's chunks) is redacted, clipped and capped per step on
    the way in, admits only the running attempt, and never raises; the stream refuses an
    unscoped transcript.
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app import main
from apps.api.tests import log_seed
from apps.api.tests.identity_fixtures import IdentityWorld
from apps.api.tests.test_event_stream import _collect
from boss_engine.services import event_stream as es
from boss_engine.services import step_output

SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    w.viewer_a = w.person("live-viewer-a")
    w.bind(w.viewer_a, "viewer", project=w.project_a)
    w.owner = w.person("live-owner")
    w.bind(w.owner, "owner")
    # Reads the activity log of project A, and nothing else: not a build's transcript.
    w.activity_only = w.person("live-activity-only")
    w.bind(w.activity_only, w.custom_role("live_activity_only", ("activity:read",)),
           project=w.project_a)
    w.claimed()
    return w


@pytest.fixture(autouse=True)
def runs(engine, world):
    """A build in each project and a workflow run in A (the tables are reset per test)."""
    with engine.begin() as c:
        world.build_a = log_seed.build(c, project=world.project_a)
        world.build_b = log_seed.build(c, project=world.project_b)
        world.wf_a = log_seed.workflow(c, project=world.project_a)


def _viewer(engine, principal):
    from boss_engine.identity.principal import AuthContext, AuthMethod

    return es.IdentityViewer(AuthContext(principal, AuthMethod.SESSION), engine)


def _turn(engine, project, run, *, direction="tool_call", tool="Bash", content=None,
          act_id=None, ok=True) -> str:
    tid = f"turn_{uuid.uuid4().hex[:12]}"
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO agent_turns (id, project_id, code_task_run_id, stage, direction, "
            "tool_name, content, ok, act_id) VALUES (:i, :p, :r, 'implement', :d, :t, :c, :ok, :a)"),
            {"i": tid, "p": project, "r": run, "d": direction, "t": tool, "ok": ok, "a": act_id,
             "c": content if isinstance(content, str) else json.dumps(content or {})})
    return tid


def _listen(engine, seconds, write):
    """Notifications the real listener hears while `write` runs."""
    hub = es.Hub()
    got: list[dict] = []
    hub.publish = lambda note: got.append(note)          # type: ignore[assignment]
    listener = es.PgListener(es.libpq_dsn(engine), hub, poll=0.1)
    listener.start()
    try:
        assert listener.ready.wait(10)
        marks = write()
        deadline = time.time() + seconds
        while time.time() < deadline and not all(any(m(n) for n in got) for m in marks):
            time.sleep(0.05)
        time.sleep(0.2)
    finally:
        listener.stop()
        listener.join(5)
    return got


# ---- the triggers ------------------------------------------------------------------------------

def test_each_live_source_is_announced_at_commit_with_its_run(engine, world):
    from boss_engine.services import agent_acts

    ids: dict[str, str] = {}

    def write():
        ids["turn"] = _turn(engine, world.project_a, world.build_a, content={"command": "ls"})
        with engine.begin() as c:
            act = agent_acts.stage_act(c, project_id=world.project_a,
                                       code_task_run_id=world.build_a, stage="implement")
        ids["act_turn"] = _turn(engine, world.project_a, None, act_id=act["act_id"],
                                content={"command": "pwd"})
        with engine.connect() as c:
            tx = c.begin()
            c.execute(text("INSERT INTO agent_turns (id, project_id, code_task_run_id, direction) "
                           "VALUES ('turn_rolled_back_live', :p, :r, 'tool_call')"),
                      {"p": world.project_a, "r": world.build_a})
            tx.rollback()
        with engine.begin() as c:
            ids["step"] = log_seed.step(c, workflow_run_id=world.wf_a, step_id="plan",
                                        status="running", project=world.project_a,
                                        created_at=datetime.now(timezone.utc))
            c.execute(text("UPDATE workflow_step_runs SET status = 'succeeded' WHERE id = :i"),
                      {"i": ids["step"]})
            c.execute(text("UPDATE workflow_step_runs SET heartbeat_at = now() WHERE id = :i"),
                      {"i": ids["step"]})               # not a state change: not announced
            ids["meeting"] = f"mrun_{uuid.uuid4().hex[:10]}"
            c.execute(text("INSERT INTO meeting_runs (id, project_id, directive) VALUES (:i, :p, 'x')"),
                      {"i": ids["meeting"], "p": world.project_a})
        with engine.begin() as c:
            log_seed.step(c, workflow_run_id=world.wf_a, step_id="pull", status="running",
                          project=world.project_a, created_at=datetime.now(timezone.utc))
        assert _writer(engine, world, "pull").write("pulling image")
        return [lambda n: n.get("source") == "output"]

    got = _listen(engine, 10, write)
    turns = [n for n in got if n.get("source") == "turn"]
    assert {n["id"] for n in turns} == {ids["turn"], ids["act_turn"]}
    assert all(n["run_id"] == world.build_a and n["event_type"] == "agent_turn.tool_call"
               for n in turns)                          # the act's turn belongs to the act's run
    steps = [n for n in got if n.get("source") == "step" and n.get("row_id") == ids["step"]]
    assert [n["id"].split(":")[2] for n in steps] == ["running", "succeeded"]
    assert all(n["run_id"] == world.wf_a and n["row_id"] == ids["step"] for n in steps)
    assert [n["row_id"] for n in got if n.get("source") == "meeting"] == [ids["meeting"]]
    outputs = [n for n in got if n.get("source") == "output"]
    assert len(outputs) == 1 and outputs[0]["run_id"] == world.wf_a


# ---- interest ------------------------------------------------------------------------------------

def test_a_stream_gets_live_rows_only_when_it_asks_and_transcripts_only_for_named_runs():
    turn = {"source": "turn", "id": "t1", "project_id": "p", "event_type": "agent_turn.tool_call",
            "run_id": "r1"}
    step = {"source": "step", "id": "s1", "project_id": "p", "event_type": "workflow.step_state",
            "run_id": "r9"}
    event = {"id": "e1", "project_id": "p", "event_type": "code_task.started"}
    events_only = es.Interest.parse(None, "p")
    assert events_only.matches(event) and not events_only.matches(turn)
    assert not events_only.matches(step) and not events_only.live
    live = es.Interest.parse(None, "p", "event,turn,step", "r1")
    assert live.live and live.matches(turn) and live.matches(event)
    assert live.matches(step)                            # state is project-wide
    assert not live.matches({**turn, "run_id": "r2"})
    assert not es.Interest.parse(None, "p", "turn", None).matches(turn)
    assert es.Interest.parse(None, "p", "bogus,step", None).sources == {"step"}
    # A callback listener (the run plane's host waiters) asks for events: no transcript reaches it.
    hub, heard = es.Hub(), []
    hub.listen(es.Interest.parse("agent.run_admitted", None), heard.append)
    hub.publish({**turn, "event_type": "agent.run_admitted"})
    assert heard == []


def test_a_step_change_is_the_workflow_advancers_note_read_once():
    """No second trigger on workflow_step_runs: the advancer's wake note (BOSSAPP-1508) carries
    the step, and the listener reads it as the stream's `step` source; a run's wake is not one."""
    note = es.step_note({"run": "wfr_1", "project_id": "p", "step": "wsr_1", "status": "running",
                         "attempt": 2})
    assert note == {"source": "step", "id": "step:wsr_1:running:2", "row_id": "wsr_1",
                    "project_id": "p", "event_type": "workflow.step_state", "run_id": "wfr_1"}
    assert es.step_note({"run": "wfr_1", "project_id": "p"}) is None
    schema = (Path(main.__file__).resolve().parents[3] / "db" / "schema.sql").read_text()
    # The LAST definition is the one installed (a later CREATE OR REPLACE wins).
    last = schema[schema.rindex("FUNCTION boss_workflow_wake_step()"):]
    assert "'step', NEW.id, 'status', NEW.status" in last[:last.index("END $$")]
    assert "boss_step_state_notify" not in schema


# ---- payloads ------------------------------------------------------------------------------------

def test_a_turn_is_the_tool_logs_projection_redacted_and_clipped(engine, world):
    call = _turn(engine, world.project_a, world.build_a,
                 content={"command": f"curl -H 'Authorization: token {SECRET}' https://x"})
    result = _turn(engine, world.project_a, world.build_a, direction="tool_result",
                   content="x" * 5000 + f" {SECRET}", ok=False)
    prompt = _turn(engine, world.project_a, world.build_a, direction="prompt", tool="",
                   content="the customer's whole source file")
    c = es.fetch_turn(engine, call)
    assert c["source"] == "turn" and c["entity_id"] == world.build_a
    assert c["data"]["arg"].startswith("curl") and SECRET not in json.dumps(c, default=str)
    r = es.fetch_turn(engine, result)
    assert r["data"]["error"] and len(r["data"]["error"]) <= 2_001 and r["data"]["ok"] is False
    assert SECRET not in json.dumps(r, default=str)
    p = es.fetch_turn(engine, prompt)
    assert "source file" not in json.dumps(p, default=str)
    assert es.permission_for_row(c) == "code_task:read"
    big = {"output": "y" * 40_000, "step_id": "build", "ok": True}
    clipped = es.bounded_data(big)
    assert clipped["_clipped"] and clipped["step_id"] == "build" and "output" not in clipped
    assert es.bounded_data({"a": 1}) == {"a": 1}


# ---- authorization -------------------------------------------------------------------------------

def test_a_transcript_reaches_only_a_viewer_who_may_read_that_build(engine, world):
    mine = _turn(engine, world.project_a, world.build_a, content={"command": "make"})
    theirs = _turn(engine, world.project_b, world.build_b, content={"command": "make"})
    interest = es.Interest.parse(None, None, "turn", f"{world.build_a},{world.build_b}")
    hub = es.Hub()

    def feed():
        for tid, run in ((mine, world.build_a), (theirs, world.build_b)):
            hub.publish({"source": "turn", "id": tid, "run_id": run,
                         "project_id": world.project_a if run == world.build_a else world.project_b,
                         "event_type": "agent_turn.tool_call"})

    def ids(principal):
        seen = asyncio.run(_collect(engine, hub, _viewer(engine, principal), interest, feed))
        return [e["id"] for e in seen if e["kind"] == "message"]

    assert ids(world.viewer_a) == [mine]
    assert ids(world.owner) == [mine, theirs]
    assert ids(world.activity_only) == []               # activity:read is not code_task:read


# ---- resuming --------------------------------------------------------------------------------------

def test_last_event_id_resumes_turns_and_output_where_they_were(engine, world):
    first = _turn(engine, world.project_a, world.build_a, content={"command": "one"})
    _running_step(engine, world, "build")
    _writer(engine, world, "build").write("chunk one")
    interest = es.Interest.parse(None, world.project_a, "event,turn,output",
                                 f"{world.build_a},{world.wf_a}")
    owner = _viewer(engine, world.owner)
    hub = es.Hub()
    row = es.fetch_turn(engine, first)
    with engine.connect() as c:
        out = c.execute(text("SELECT id, created_at FROM workflow_step_output_chunks "
                             "WHERE workflow_run_id = :r"), {"r": world.wf_a}).mappings().one()
    cur = es.Cursor(turn=(row["_cursor_at"].isoformat(), first),
                    output=(out["created_at"].isoformat(), out["id"]))
    later_turn = _turn(engine, world.project_a, world.build_a, content={"command": "two"})
    _writer(engine, world, "build").write("chunk two")
    seen = asyncio.run(_collect(engine, hub, owner, interest, lambda: None,
                                last_event_id=cur.encode(), seconds=0.3))
    body = asyncio.run(_raw(engine, hub, owner, interest, cur.encode()))
    msgs = [e for e in seen if e["kind"] == "message"]
    assert [m["id"] for m in msgs if m["source"] == "turn"] == [later_turn]
    assert [m["data"]["chunk"] for m in msgs if m["source"] == "output"] == ["chunk two"]
    assert [m["data"]["writer"] for m in msgs if m["source"] == "output"] == ["tester:step:build#1"]
    # Every live message's id is the cursor, and `ready` follows the replay.
    assert "id: c1:" in body and body.index("event: ready") > body.index("chunk two")
    at = ("2026-01-01T00:00:00+00:00", "x")
    assert es.Cursor.decode(es.Cursor(event="evt_1", turn=at, output=at).encode()) == es.Cursor(
        "evt_1", at, at)
    assert es.Cursor.decode("evt_9") == es.Cursor(event="evt_9")


async def _raw(engine, hub, viewer, interest, last):
    out = []
    async for chunk in es.stream(engine, hub, viewer, interest, last_event_id=last,
                                 max_seconds=0.2, heartbeat=0.1):
        out.append(chunk)
    return "".join(out)


# ---- the output stream -----------------------------------------------------------------------------

def _running_step(engine, world, step_id, attempt=1, status="running"):
    with engine.begin() as c:
        return log_seed.step(c, workflow_run_id=world.wf_a, step_id=step_id, status=status,
                             attempt=attempt, project=world.project_a,
                             created_at=datetime.now(timezone.utc))


def _writer(engine, world, step_id, attempt=1, stream="stdout"):
    return step_output.writable(engine, project_id=world.project_a, run_id=world.wf_a,
                                step_id=step_id, attempt=attempt, principal="tester",
                                stream=stream)


def _chunks(engine, run, step):
    with engine.connect() as c:
        return [dict(r) for r in c.execute(text(
            "SELECT stream, content, writer_provenance FROM workflow_step_output_chunks "
            "WHERE workflow_run_id = :r AND step_id = :s ORDER BY created_at, id"),
            {"r": run, "s": step}).mappings()]


def test_a_steps_writable_is_redacted_clipped_capped_per_step_and_never_raises(
        engine, world, monkeypatch):
    """getWritable() over BOSSAPP-1541's chunks: the cap is the STEP's, counted from the rows
    across writers and streams; once its one marker is written nothing more is kept."""
    run = world.wf_a
    _running_step(engine, world, "capped")
    out = _writer(engine, world, "capped")
    assert out.write(f"token {SECRET}") and out.write({"progress": 0.5})
    assert out.write("z" * (step_output.MAX_CHUNK_CHARS + 50))
    monkeypatch.setattr(step_output, "MAX_CHUNKS", 6)
    other = _writer(engine, world, "capped", stream="stderr")
    assert other.write("four") is True
    assert out.write("five") is True
    assert other.write("six") is False                   # reaches the cap: one marker instead
    assert _writer(engine, world, "capped").write("seven") is False
    got = _chunks(engine, run, "capped")
    assert [g["stream"] for g in got] == ["stdout", "stdout", "stdout", "stderr", "stdout", "event"]
    assert got[-1]["content"].startswith("[output stopped here:")
    assert SECRET not in json.dumps(got) and got[1]["content"] == '{"progress": 0.5}'
    assert len(got[2]["content"]) <= step_output.MAX_CHUNK_CHARS + 1
    assert {g["writer_provenance"] for g in got} == {"tester:step:capped#1"}
    _running_step(engine, world, "broken")
    from boss_engine.services import step_output_auth

    monkeypatch.setattr(step_output_auth, "append_step_output_chunk",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db")))
    assert _writer(engine, world, "broken").write("anything") is False   # never fails the step


def test_a_finished_step_and_a_stale_attempt_take_nothing(engine, world):
    run = world.wf_a
    _running_step(engine, world, "done", status="succeeded")
    late = _writer(engine, world, "done")
    assert late.write("too late") is False and "finished" in late.refused
    _running_step(engine, world, "retried", attempt=2)
    stale = _writer(engine, world, "retried", attempt=1)
    assert stale.write("old attempt") is False and stale.refused
    assert _chunks(engine, run, "done") == [] and _chunks(engine, run, "retried") == []


def test_a_credential_straddling_a_limit_is_redacted_whole_before_the_cut():
    """Cut, then redact left `ghp_A1b2C3…` at the limit, which no pattern recognizes."""
    head = SECRET[:12]
    for limit, clip in ((es.LIVE_TEXT_CHARS, es._clip),
                        (step_output.MAX_CHUNK_CHARS, step_output.redact_chunk)):
        planted = "x" * (limit - 11) + " " + SECRET + " more"   # the cut lands 10 chars in
        assert head not in clip(planted), limit
        assert "ghp_" not in clip(planted), limit


def test_the_pre_scan_cut_never_lands_inside_a_token():
    """Reviewer's probe (#399): redaction shrinks ~30 KB of PEM keys far below the chunk limit,
    so a token cut by the 32 KB pre-scan would survive as its prefix (`ghp_A1b2C3…`)."""
    pem = ("-----BEGIN RSA PRIVATE KEY-----\n" + "MIIEow" * 490
           + "\n-----END RSA PRIVATE KEY-----\n")
    body = pem * 10
    probe = body + "f" * (step_output.SCAN_CHARS - 11 - len(body)) + " " + SECRET + " tail"
    assert len(probe) > step_output.SCAN_CHARS
    out = step_output.redact_chunk(probe)
    assert len(out) < step_output.MAX_CHUNK_CHARS         # redaction did shrink it below the cut
    assert "ghp_" not in out and SECRET[:10] not in out
    assert "MIIEow" * 10 not in out                        # the keys were redacted
    # The cut goes back to a break; text with no break in the window is dropped, never split.
    assert step_output.word_cut("abc def" + "x" * 50, 10) == "abc"
    assert step_output.word_cut("x" * 50, 10) == ""
    assert step_output.word_cut("short", 10) == "short"


def test_an_unreadable_last_event_id_is_a_resync_not_a_broken_stream(engine, world):
    interest = es.Interest.parse(None, world.project_a, "event,turn,output", world.build_a)
    for bad in ("c1:|not-a-time~turn_x|", "c1:|2026-01-01~t|nan", "c1:|no-tilde|"):
        assert es.Cursor.decode(bad).bad, bad
        body = asyncio.run(_raw(engine, es.Hub(), _viewer(engine, world.owner), interest, bad))
        assert "event: resync" in body and "event: ready" in body, bad


def test_the_advancers_listener_gets_its_wake_note_unchanged(engine, world):
    """Only the event hub's listener reads a wake note as step state; the workflow advancer's
    own listener of that channel still gets `run` (review of #399, P0)."""
    hub = es.Hub()
    got: list[dict] = []
    hub.publish = lambda note: got.append(note)          # type: ignore[assignment]
    listener = es.PgListener(es.libpq_dsn(engine), hub, channel=es.WAKE_CHANNEL, poll=0.1)
    listener.start()
    try:
        assert listener.ready.wait(10)
        step = _running_step(engine, world, "woken")
        deadline = time.time() + 10
        while time.time() < deadline and not any(n.get("step") == step for n in got):
            time.sleep(0.05)
    finally:
        listener.stop()
        listener.join(5)
    mine = [n for n in got if n.get("step") == step]
    assert mine and mine[0]["run"] == world.wf_a and "source" not in mine[0]


def test_the_stream_refuses_an_unscoped_transcript_and_reads_output_like_its_get(
        engine, world):
    client = TestClient(main.app, raise_server_exceptions=False)
    _running_step(engine, world, "deploy")
    _writer(engine, world, "deploy").write(f"pushed with {SECRET}")
    with world.acting_as(world.ctx(world.owner)):
        unscoped = client.get("/v1/events/stream", params={
            "project_id": world.project_a, "sources": "turn", "max_seconds": 1})
        scoped = client.get("/v1/events/stream", params={
            "project_id": world.project_a, "sources": "event,step,output", "run_id": world.wf_a,
            "max_seconds": 1})
    assert unscoped.status_code == 400
    assert scoped.status_code == 200 and "event: ready" in scoped.text
    row = es.fetch_output(engine, _chunk_id(engine, world.wf_a, "deploy"))
    assert es.permission_for_row(row) == "workflow:read"
    assert SECRET not in json.dumps(row, default=str) and row["data"]["step_id"] == "deploy"


def test_a_secret_posted_with_the_run_token_never_reaches_get_or_the_stream(engine, world):
    """The run-token POST (BOSSAPP-1541) stores what GET .../output and every live subscriber
    read: it is redacted where every writer goes through (append_step_output_chunk), before it
    is stored (review of #419)."""
    from boss_engine.services import step_output_auth as auth

    _running_step(engine, world, "echo")
    token = auth.mint_step_output_token(auth.default_step_output_secret(), run_id=world.wf_a,
                                        step_id="echo", attempt=1, principal="step-runner")
    client = TestClient(main.app, raise_server_exceptions=False)
    url = f"/v1/workflow-runs/{world.wf_a}/steps/echo/output"
    with world.acting_as(world.ctx(world.owner)):
        wrote = client.post(url, headers={auth.STEP_RUN_TOKEN_HEADER: token},
                            json={"project_id": world.project_a, "attempt": 1,
                                  "content": f"$ echo $GITHUB_TOKEN\n{SECRET}\n"})
        read = client.get(url, params={"project_id": world.project_a})
    assert wrote.status_code == 201, wrote.text
    assert read.status_code == 200 and SECRET not in read.text and SECRET[:12] not in read.text
    with engine.connect() as c:
        stored = c.execute(text("SELECT content FROM workflow_step_output_chunks "
                                "WHERE workflow_run_id = :r AND step_id = 'echo'"),
                           {"r": world.wf_a}).scalar()
    assert SECRET not in stored and "echo $GITHUB_TOKEN" in stored
    pushed = es.fetch_output(engine, _chunk_id(engine, world.wf_a, "echo"))
    assert SECRET not in json.dumps(pushed, default=str)


def _chunk_id(engine, run, step):
    with engine.connect() as c:
        return c.execute(text("SELECT id FROM workflow_step_output_chunks WHERE workflow_run_id = :r "
                              "AND step_id = :s LIMIT 1"), {"r": run, "s": step}).scalar()


def test_cleanup(engine, world):
    with engine.begin() as c:
        for table in ("agent_turns", "workflow_step_output_chunks", "events", "meeting_runs"):
            c.execute(text(f"DELETE FROM {table} WHERE project_id IN (:a, :b)"),
                      {"a": world.project_a, "b": world.project_b})
