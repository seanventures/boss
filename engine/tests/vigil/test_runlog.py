"""The run log (vigil/runlog.py): chunks in the run's folder, merged by time, read by cursor."""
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


@pytest.fixture()
def folder(tmp_path):
    return LocalStore(tmp_path), run_prefix("o", "t", "p", "vr_1")


def test_a_writer_flushes_chunks_into_the_run_folder_and_never_on_every_line(folder):
    store, prefix = folder
    clock = Clock()
    log = runlog.RunLog(store, prefix, "collect_region", region="us-east-1", clock=clock)
    for i in range(3):
        log.line(f"query availability_{i} · 12 series")
    assert [k for k in (x.key for x in store.list(prefix)) if "/log/" in k] == []   # buffered
    log.flush()
    keys = [x.key for x in store.list(prefix) if "/log/" in x.key]
    assert len(keys) == 1 and "/log/collect_region.us-east-1/" in keys[0]
    lines = [json.loads(r) for r in store.read(keys[0]).decode().splitlines()]
    assert [r["msg"] for r in lines] == [f"query availability_{i} · 12 series" for i in range(3)]
    assert all(r["region"] == "us-east-1" and r["step"] == "collect_region" for r in lines)
    # Size and time both flush.
    for i in range(runlog.FLUSH_LINES):
        log.line("x")
    assert len([x for x in store.list(prefix) if "/log/" in x.key]) == 2
    log.line("y")
    clock.t += runlog.FLUSH_S + 0.1
    log.line("z")
    assert len([x for x in store.list(prefix) if "/log/" in x.key]) == 3


def test_exception_text_is_clipped_to_one_short_line():
    err = ValueError("first line of the reason\n  Traceback (most recent call last):\n  secret payload")
    assert runlog.error_words(err) == "ValueError: first line of the reason"
    assert len(runlog.clip("a" * 1000)) == runlog.MAX_LINE
    assert "\n" not in runlog.clip("one\ntwo")


def test_shards_written_by_separate_workers_merge_by_time_and_the_cursor_moves_on(folder):
    store, prefix = folder
    clock = Clock()
    a = runlog.RunLog(store, prefix, "collect_region", region="eu-west-1", clock=clock)
    b = runlog.RunLog(store, prefix, "collect_region", region="na-east-1", clock=clock)
    a.line("collect eu-west-1 · started")
    clock.t += 1
    b.line("collect na-east-1 · started")
    clock.t += 1
    a.line("collect eu-west-1 · 36 series · 4 findings")
    b.flush()
    a.flush()
    first = runlog.read(store, prefix)
    assert [r["msg"] for r in first["lines"]] == [
        "collect eu-west-1 · started", "collect na-east-1 · started",
        "collect eu-west-1 · 36 series · 4 findings"]
    assert first["cursor"] > 0
    clock.t += 30
    b.line("collect na-east-1 · not collected (no_data)", level="warn")
    b.flush()
    nxt = runlog.read(store, prefix, after=first["cursor"])
    seen = {r["id"] for r in first["lines"]}
    # The grace window may bring back recent lines; their ids let the reader drop them.
    assert [r["msg"] for r in nxt["lines"] if r["id"] not in seen] == ["collect na-east-1 · not collected (no_data)"]
    assert nxt["cursor"] > first["cursor"]
    # Nothing new: no lines, the same cursor.
    again = runlog.read(store, prefix, after=nxt["cursor"] + runlog.GRACE_MS + 1)
    assert again["lines"] == []


def test_a_first_read_of_a_long_log_returns_the_newest_lines_and_says_so(folder):
    store, prefix = folder
    log = runlog.RunLog(store, prefix, "validate", clock=Clock())
    for i in range(30):
        log.line(f"line {i}")
    log.flush()
    got = runlog.read(store, prefix, limit=10)
    assert got["truncated"] is True and [r["msg"] for r in got["lines"]][-1] == "line 29"
    assert len(got["lines"]) == 10


def test_say_writes_only_inside_a_step(folder):
    store, prefix = folder
    runlog.say("nobody hears this")
    log = runlog.RunLog(store, prefix, "render", clock=Clock())
    with runlog.logging_to(log):
        runlog.say("render v2")
    assert [r["msg"] for r in runlog.read(store, prefix)["lines"]] == ["render v2"]


def test_the_step_wrapper_logs_start_end_and_error(folder, monkeypatch):
    store, prefix = folder
    opened = []

    def fake_open(connection, app_settings, key, context, inputs, run_id=None):
        log = runlog.RunLog(store, prefix, key.split(".", 1)[1], clock=Clock())
        opened.append(log)
        return log

    monkeypatch.setattr(capabilities, "_open_log", fake_open)
    monkeypatch.setitem(capabilities._HANDLERS, "vigil.render",
                        lambda *a: {"report_version": 2, "problems_new": 3, "status": "succeeded"})
    capabilities.run("vigil.render", None, type("Ctx", (), {"settings": object()})(), "p", {}, {}, {})
    msgs = [r["msg"] for r in runlog.read(store, prefix)["lines"]]
    assert msgs[0] == "render started" and msgs[1].startswith("render v2 · 3 new problems")

    def boom(*a):
        raise RuntimeError("the source answered 503\nwith a long body")

    monkeypatch.setitem(capabilities._HANDLERS, "vigil.impact", boom)
    with pytest.raises(RuntimeError):
        capabilities.run("vigil.impact", None, type("Ctx", (), {"settings": object()})(), "p", {}, {}, {})
    last = [r for r in runlog.read(store, prefix)["lines"] if r["step"] == "impact"][-1]
    assert last["level"] == "error" and last["msg"] == "impact failed · RuntimeError: the source answered 503"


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

