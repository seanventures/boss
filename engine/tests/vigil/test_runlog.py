"""The run log (vigil/runlog.py): chunks in the run's folder, merged by time, read by a lossless
cursor (#548 review: no lost lines, no clocks, list only log/, redacted text)."""
from __future__ import annotations

import json

import pytest

from boss_engine.vigil import capabilities, runlog
from boss_engine.vigil.store import run_prefix
from boss_engine.vigil.store.local import LocalStore


class Clock:
    def __init__(self, t: float = 1_765_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class CountingStore(LocalStore):
    """A local store that records what each listing asked for."""

    def __init__(self, root) -> None:
        super().__init__(root)
        self.listed: list[tuple[str, str]] = []

    def list(self, prefix, sub=""):
        self.listed.append((prefix, sub))
        return super().list(prefix, sub)


@pytest.fixture()
def folder(tmp_path):
    return CountingStore(tmp_path), run_prefix("o", "t", "p", "vr_1")


def _keys(store, prefix):
    return [x.key for x in store.list(prefix, "log")]


def test_a_writer_flushes_chunks_into_the_run_folder_and_never_on_every_line(folder):
    store, prefix = folder
    clock = Clock()
    log = runlog.RunLog(store, prefix, "collect_region", region="us-east-1", clock=clock)
    for i in range(3):
        log.line(f"query availability_{i} · 12 series")
    assert _keys(store, prefix) == []                    # buffered
    log.flush()
    keys = _keys(store, prefix)
    assert len(keys) == 1 and "/log/collect_region.us-east-1/" in keys[0]
    lines = [json.loads(r) for r in store.read(keys[0]).decode().splitlines()]
    assert [r["msg"] for r in lines] == [f"query availability_{i} · 12 series" for i in range(3)]
    assert all(r["region"] == "us-east-1" and r["step"] == "collect_region" for r in lines)
    for _ in range(runlog.FLUSH_LINES):                   # size flushes
        log.line("x")
    assert len(_keys(store, prefix)) == 2
    log.line("y")
    clock.t += runlog.FLUSH_S + 0.1                       # time flushes
    log.line("z")
    assert len(_keys(store, prefix)) == 3


def test_writers_on_one_shard_in_one_millisecond_never_overwrite_or_share_ids(folder):
    store, prefix = folder
    clock = Clock()                                       # every writer: the same millisecond
    writers = [runlog.RunLog(store, prefix, "collect_region", clock=clock) for _ in range(3)]
    for i, w in enumerate(writers):
        w.line(f"line {i}a")
        w.line(f"line {i}b")
        w.flush()
    got = runlog.read(store, prefix)["lines"]
    assert sorted(r["msg"] for r in got) == sorted(f"line {i}{s}" for i in range(3) for s in "ab")
    assert len({r["id"] for r in got}) == 6
    assert len(_keys(store, prefix)) == 3


def test_exception_and_log_text_are_redacted_and_one_short_line():
    err = ValueError("auth failed for token=abcd1234efgh\n  Traceback (most recent call last):\n  payload")
    words = runlog.error_words(err)
    assert words.startswith("ValueError: auth failed for token=") and "abcd1234efgh" not in words
    assert "Traceback" not in words
    long = runlog.clip("word " * 400)
    assert len(long) == runlog.MAX_LINE and long.endswith("…")
    assert "user@example.com" not in runlog.clip("mailed user@example.com")


def test_ids_in_line_fields_are_kept_while_the_message_is_redacted(folder):
    store, prefix = folder
    log = runlog.RunLog(store, prefix, "root_cause", clock=Clock())
    log.line("root cause P-1 · asked user@example.com", agent_run="arun_0123456789abcdef0123", problem="P-1")
    log.flush()
    rec = runlog.read(store, prefix)["lines"][0]
    assert rec["agent_run"] == "arun_0123456789abcdef0123" and rec["problem"] == "P-1"
    assert "user@example.com" not in rec["msg"]


def test_the_cursor_is_lossless_whatever_the_writers_clocks_say(folder):
    store, prefix = folder
    now = Clock()
    a = runlog.RunLog(store, prefix, "collect_region", region="eu-west-1", clock=now)
    a.line("collect eu-west-1 · started")
    a.flush()
    first = runlog.read(store, prefix)
    assert [r["msg"] for r in first["lines"]] == ["collect eu-west-1 · started"]
    # A worker whose clock lags by an hour writes AFTER the first read: still returned.
    lagging = runlog.RunLog(store, prefix, "collect_region", region="na-east-1", clock=Clock(now.t - 3600))
    lagging.line("collect na-east-1 · started")
    lagging.flush()
    a.line("collect eu-west-1 · 36 series · 4 findings")
    a.flush()
    nxt = runlog.read(store, prefix, after=first["cursor"])
    assert sorted(r["msg"] for r in nxt["lines"]) == ["collect eu-west-1 · 36 series · 4 findings",
                                                      "collect na-east-1 · started"]
    # Nothing is sent twice, and nothing new means nothing.
    assert runlog.read(store, prefix, after=nxt["cursor"])["lines"] == []
    assert runlog.parse_cursor("garbage,0123456789ab.3") == {"0123456789ab": 3}


def test_polling_lists_only_the_log_not_the_run_folder(folder):
    store, prefix = folder
    store.put(f"{prefix}/series/eu-west-1/s1.parquet", b"x" * 10)
    log = runlog.RunLog(store, prefix, "render", clock=Clock())
    log.line("render v1")
    log.flush()
    store.listed.clear()
    runlog.read(store, prefix)
    assert store.listed == [(prefix, "log")]


def test_a_first_read_of_a_long_log_returns_the_newest_lines_and_says_so(folder):
    store, prefix = folder
    log = runlog.RunLog(store, prefix, "validate", clock=Clock())
    for i in range(30):
        log.line(f"line {i}")
    log.flush()
    got = runlog.read(store, prefix, limit=10)
    assert got["truncated"] is True and [r["msg"] for r in got["lines"]][-1] == "line 29"
    assert len(got["lines"]) == 10
    assert runlog.read(store, prefix, after=got["cursor"])["lines"] == []     # none sent twice


def test_say_writes_only_inside_a_step(folder):
    store, prefix = folder
    runlog.say("nobody hears this")
    log = runlog.RunLog(store, prefix, "render", clock=Clock())
    with runlog.logging_to(log):
        runlog.say("render v2")
    assert [r["msg"] for r in runlog.read(store, prefix)["lines"]] == ["render v2"]


def _ctx():
    return type("Ctx", (), {"settings": object()})()


def test_the_step_wrapper_logs_start_end_and_error_and_a_wait_tick_logs_nothing(folder, monkeypatch):
    from boss_engine.services.workflow_capability_runner import CapabilityWaitError

    store, prefix = folder

    def fake_open(connection, app_settings, key, context, inputs, run_id=None):
        return runlog.RunLog(store, prefix, key.split(".", 1)[1])   # a new writer every call

    monkeypatch.setattr(capabilities, "_open_log", fake_open)
    monkeypatch.setitem(capabilities._HANDLERS, "vigil.render",
                        lambda *a: {"report_version": 2, "problems_new": 3, "status": "succeeded"})
    capabilities.run("vigil.render", None, _ctx(), "p", {}, {}, {})
    msgs = [r["msg"] for r in runlog.read(store, prefix)["lines"]]
    assert msgs[0] == "render started" and msgs[1].startswith("render v2 · 3 new problems")

    # Three wait ticks, then the step runs: "started" once, and nothing from the ticks.
    ticks = {"n": 0}

    def waits_then_runs(*a):
        runlog.say("impact · reading the windows")
        ticks["n"] += 1
        if ticks["n"] <= 3:
            raise CapabilityWaitError("waiting for a slot", wait_seconds=1, kind="test")
        return {"status": "succeeded"}

    monkeypatch.setitem(capabilities._HANDLERS, "vigil.impact", waits_then_runs)
    for _ in range(3):
        with pytest.raises(CapabilityWaitError):
            capabilities.run("vigil.impact", None, _ctx(), "p", {}, {}, {})
    capabilities.run("vigil.impact", None, _ctx(), "p", {}, {}, {})
    impact = [r["msg"] for r in runlog.read(store, prefix)["lines"] if r["step"] == "impact"]
    assert impact.count("impact started") == 1
    assert impact.count("impact · reading the windows") == 1

    def boom(*a):
        raise RuntimeError("the source answered 503\nwith a long body")

    monkeypatch.setitem(capabilities._HANDLERS, "vigil.publish", boom)
    with pytest.raises(RuntimeError):
        capabilities.run("vigil.publish", None, _ctx(), "p", {}, {}, {})
    last = [r for r in runlog.read(store, prefix)["lines"] if r["step"] == "publish"][-1]
    assert last["level"] == "error" and last["msg"] == "publish failed · RuntimeError: the source answered 503"


def test_summaries_say_counts_not_content():
    assert runlog.summary("vigil.collect_region", {"collected": True, "series": 36, "findings": 4},
                          region="us-east-1", seconds=12.34) == "collect us-east-1 · 36 series · 4 findings · 12.3 s"
    assert runlog.summary("vigil.collect_region", {"collected": False, "reason": "no_data"},
                          region="xx-1") == "collect xx-1 · not collected (no_data)"
    assert runlog.summary("vigil.render", {"report_version": 2, "problems_new": 1}) == "render v2 · 1 new problems"


def test_a_fanned_out_step_is_running_until_every_region_is_done():
    from boss_engine.vigil.tasks import _step_status

    assert _step_status(["succeeded", "running", "pending"]) == "running"
    assert _step_status(["succeeded", "pending"]) == "running"      # not the first item's status
    assert _step_status(["succeeded", "succeeded"]) == "succeeded"
    assert _step_status(["succeeded", "failed"]) == "failed"
    assert _step_status(["waiting"]) == "waiting"


def test_an_earlier_page_is_read_on_demand(folder):
    store, prefix = folder
    clock = Clock()
    log = runlog.RunLog(store, prefix, "collect_region", clock=clock)
    for i in range(10):
        log.line(f"line {i}")
        clock.t += 1
    log.flush()
    lines = runlog.read(store, prefix)["lines"]
    page = runlog.read(store, prefix, before=lines[6]["t"], limit=3)
    assert [r["msg"] for r in page["lines"]] == ["line 3", "line 4", "line 5"]
    assert page["truncated"] is True


def test_a_schedule_says_whether_it_can_act(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from boss_engine.identity import grants
    from boss_engine.vigil import tasks

    assert tasks.schedule_authority(None, None, None)["state"] == "none"
    now = datetime.now(timezone.utc)
    good = SimpleNamespace(id="dlg_1", status="active", expires_at=now + timedelta(days=30), agent_ids=("a", "b"),
                           permissions=frozenset(), project_ids=("operations",), purpose="Vigil scheduled reviews")
    monkeypatch.setattr(grants, "load", lambda gid, db=None: good)
    got = tasks.schedule_authority(None, "dlg_1", "usr_1")
    assert got["state"] == "linked" and got["purpose"] == "Vigil scheduled reviews"
    assert got["scope"] == "2 agents · 1 project" and got["linked_by"] == "usr_1"
    ended = SimpleNamespace(**{**good.__dict__, "expires_at": now - timedelta(days=1)})
    monkeypatch.setattr(grants, "load", lambda gid, db=None: ended)
    assert tasks.schedule_authority(None, "dlg_1", "usr_1")["state"] == "expired"
    monkeypatch.setattr(grants, "load", lambda gid, db=None: None)
    assert tasks.schedule_authority(None, "dlg_1", "usr_1")["state"] == "expired"



def test_an_ended_agent_runs_tools_are_summarised_into_its_runs_log(folder, monkeypatch):
    from contextlib import contextmanager

    from boss_engine.vigil import jobs, runs

    store, prefix = folder
    transcript = [{"kind": "tool_call", "tool": "kg_blast_radius", "args": {"service": "nginx-edge", "depth": 2}},
                  {"kind": "tool_result", "preview": "{\"nodes\": [1, 2]}"},
                  {"kind": "tool_call", "tool": "vigil_series", "args": {"finding_id": "F-7"}},
                  {"kind": "assistant", "preview": "done"}]

    class Row(dict):
        pass

    class Conn:
        def execute(self, *a, **k):
            return type("R", (), {"mappings": lambda self: type("M", (), {"first": lambda self: Row(
                status="completed", transcript=transcript,
                usage={"prompt_tokens": 900, "completion_tokens": 100, "cost_usd_micros": 47000})})()})()

    class Engine:
        @contextmanager
        def begin(self):
            yield Conn()

    monkeypatch.setattr(runs, "row", lambda c, rid, **k: {"run_id": rid, "deleted_at": None})
    monkeypatch.setattr(runs, "folder_of", lambda settings, r, **k: (store, prefix))
    n = jobs.log_turns(Engine(), "arun_1", "operations", {"vigil_key": "vr_1:rc:P-1"})
    assert n == 3
    lines = runlog.read(store, prefix)["lines"]
    assert [r["msg"] for r in lines] == [
        "root cause P-1 · tool kg_blast_radius · service=nginx-edge · depth=2",
        "root cause P-1 · tool vigil_series · finding_id=F-7",
        "root cause P-1 · agent run completed · 2 tool calls · 1,000 tok · $0.047"]
    assert all(r["agent_run"] == "arun_1" for r in lines)
    assert jobs.log_turns(Engine(), "arun_2", "operations", {"vigil_key": "skill:x"}) == 0


def test_a_waiting_step_says_so_once_however_many_ticks(folder, monkeypatch):
    from boss_engine.services.workflow_capability_runner import CapabilityWaitError

    store, prefix = folder
    monkeypatch.setattr(capabilities, "_open_log",
                        lambda c, s, key, ctx, inp, run_id=None: runlog.RunLog(store, prefix, key.split(".", 1)[1]))

    def waits(*a):
        raise CapabilityWaitError("the validator agent is working (job arun_1)", wait_seconds=1, kind="agent_job")

    monkeypatch.setitem(capabilities._HANDLERS, "vigil.validate", waits)
    first = None
    for _ in range(4):
        with pytest.raises(CapabilityWaitError):
            capabilities.run("vigil.validate", None, _ctx(), "p", {}, {}, {})
        if first is None:
            first = runlog.read(store, prefix)
    lines = runlog.read(store, prefix)["lines"]
    assert [r["msg"] for r in lines] == ["validate waiting · the validator agent is working (job arun_1)"]
    assert runlog.read(store, prefix, after=first["cursor"])["lines"] == []      # never re-sent


def test_tool_arguments_in_the_turn_summary_are_redacted_before_they_are_shortened(folder, monkeypatch):
    from contextlib import contextmanager

    from boss_engine.vigil import jobs, runs

    store, prefix = folder
    secretish = "Bearer abcdef0123456789abcdef0123456789"
    transcript = [{"kind": "tool_call", "tool": "ticket_search",
                   "args": {"reporter": "a.very.long.person.name@example.com", "auth": secretish, "q": "nginx"}}]

    class Conn:
        def execute(self, *a, **k):
            return type("R", (), {"mappings": lambda self: type("M", (), {"first": lambda self: {
                "status": "completed", "transcript": transcript, "usage": {}}})()})()

    class Engine:
        @contextmanager
        def begin(self):
            yield Conn()

    monkeypatch.setattr(runs, "row", lambda c, rid, **k: {"run_id": rid, "deleted_at": None})
    monkeypatch.setattr(runs, "folder_of", lambda settings, r, **k: (store, prefix))
    jobs.log_turns(Engine(), "arun_9", "operations", {"vigil_key": "vr_1:rc:P-1"})
    tool_line = runlog.read(store, prefix)["lines"][0]["msg"]
    assert tool_line.startswith("root cause P-1 · tool ticket_search")
    # Cut to 30 first, this email read "a.very.long.person.name@exampl", which no redactor knows.
    for leak in ("a.very.long.person", "exampl", "abcdef0123"):
        assert leak not in tool_line
    assert "q=nginx" in tool_line



def test_a_lines_own_finding_and_problem_ids_survive_redaction(folder):
    store, prefix = folder
    log = runlog.RunLog(store, prefix, "validate", clock=Clock())
    log.line("validate 3f9a1c2b4d5e6f70 → agent (codex) · token 0123456789abcdef0123", finding="3f9a1c2b4d5e6f70")
    log.line("root cause 9e8d7c6b5a4f3e2d · investigating", problem="9e8d7c6b5a4f3e2d")
    log.flush()
    msgs = [r["msg"] for r in runlog.read(store, prefix)["lines"]]
    assert msgs[0].startswith("validate 3f9a1c2b4d5e6f70 → agent") and "0123456789abcdef0123" not in msgs[0]
    assert msgs[1] == "root cause 9e8d7c6b5a4f3e2d · investigating"


def test_the_turn_summarys_closing_line_keeps_its_finding_id(folder, monkeypatch):
    from contextlib import contextmanager

    from boss_engine.vigil import jobs, runs

    store, prefix = folder

    class Conn:
        def execute(self, *a, **k):
            return type("R", (), {"mappings": lambda self: type("M", (), {"first": lambda self: {
                "status": "completed", "transcript": [], "usage": {"prompt_tokens": 10}}})()})()

    class Engine:
        @contextmanager
        def begin(self):
            yield Conn()

    monkeypatch.setattr(runs, "row", lambda c, rid, **k: {"run_id": rid, "deleted_at": None})
    monkeypatch.setattr(runs, "folder_of", lambda settings, r, **k: (store, prefix))
    jobs.log_turns(Engine(), "arun_3", "operations", {"vigil_key": "vr_1:val:3f9a1c2b4d5e6f70"})
    line = runlog.read(store, prefix)["lines"][-1]
    assert line["msg"].startswith("validate 3f9a1c2b4d5e6f70 · agent run completed")
    assert line["finding"] == "3f9a1c2b4d5e6f70"

