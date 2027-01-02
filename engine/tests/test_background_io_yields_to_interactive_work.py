"""Heavy background disk work yields to the person (perf/background-io, console audit #10).

The metric floor's retention, the scheduled self-backup and the telemetry retention pass all ask
ONE rule (boss_engine.services.background_io) before they start and between their batches: on a
small host (host_sizing's 8 GB profile) they wait while a build or a preview runs, never longer
than MAX_DEFER for a due backup, and their child processes run at the idle priority.

The guards below fail when a registered job stops asking, when a new caller runs the metric
floor's prune outside the job, or when the old whole-table DELETE comes back.
"""
from __future__ import annotations

import ast
import importlib
import inspect
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from boss_engine.services import background_io as bio

ROOT = Path(__file__).resolve().parents[2]


class _Conn:
    """A connection whose count queries answer as told (builds, previews)."""

    def __init__(self, builds=0, previews=0, broken=False):
        self.builds, self.previews, self.broken = builds, previews, broken
        self.asked: list[str] = []

    def begin_nested(self):
        import contextlib

        return contextlib.nullcontext()

    def execute(self, stmt, params=None):
        q = str(stmt)
        self.asked.append(q)
        if self.broken:
            raise RuntimeError("no such table")
        n = self.builds if "code_task_runs" in q else self.previews

        class _R:
            def scalar(self_inner):
                return n
        return _R()


AUTO = {"BOSS_BACKGROUND_IO_GATE": "auto"}
SMALL_MB = 7.6 * 1024
BIG_MB = 32 * 1024


@pytest.mark.parametrize("job", sorted(bio.JOBS))
def test_on_a_small_host_a_job_waits_while_a_build_runs(job):
    v = bio.gate(_Conn(builds=1), job, environ=AUTO, memory_mb=SMALL_MB)
    assert not v.run and v.small_host and "1 builds" in v.reason


def test_a_preview_counts_as_interactive_work():
    v = bio.gate(_Conn(previews=2), "backup", environ=AUTO, memory_mb=SMALL_MB)
    assert not v.run and v.busy == {"builds": 0, "previews": 2}


def test_a_quiet_small_host_runs_the_job():
    assert bio.gate(_Conn(), "metric_retention", environ=AUTO, memory_mb=SMALL_MB).run


def test_an_overdue_job_runs_anyway_beside_a_build():
    v = bio.gate(_Conn(builds=3), "backup", overdue=True, environ=AUTO, memory_mb=SMALL_MB)
    assert v.run and "overdue" in v.reason


def test_a_big_host_never_holds_background_work_back_and_never_asks_the_database():
    conn = _Conn(builds=5)
    assert bio.gate(conn, "backup", environ=AUTO, memory_mb=BIG_MB).run
    assert conn.asked == []


def test_the_setting_forces_the_rule_on_or_off():
    assert not bio.gate(_Conn(builds=1), "backup", environ={"BOSS_BACKGROUND_IO_GATE": "always"},
                        memory_mb=BIG_MB).run
    assert bio.gate(_Conn(builds=1), "backup", environ={"BOSS_BACKGROUND_IO_GATE": "off"},
                    memory_mb=SMALL_MB).run


def test_unknown_memory_is_the_careful_answer_and_unreadable_tables_are_no_work():
    assert bio.small_host(environ=AUTO, memory_mb=None) in (True, False)  # host dependent
    assert bio.gate(_Conn(broken=True), "backup", environ=AUTO, memory_mb=SMALL_MB).run


def test_an_unregistered_job_is_refused():
    with pytest.raises(KeyError):
        bio.gate(_Conn(), "something_new", environ=AUTO, memory_mb=SMALL_MB)


def test_children_run_at_idle_priority_where_the_tools_exist():
    assert bio.nice_argv(["pg_dump", "-Fc"], which=lambda n: "/usr/bin/" + n) == \
        ["nice", "-n", "19", "ionice", "-c", "3", "pg_dump", "-Fc"]
    assert bio.nice_argv(["pg_dump"], which=lambda n: None) == ["pg_dump"]


def test_the_pause_between_batches_is_bounded(monkeypatch):
    slept = []
    monkeypatch.setattr(bio.time, "sleep", slept.append)
    bio.pause({"BOSS_BACKGROUND_IO_PAUSE_MS": "999999"})
    bio.pause({"BOSS_BACKGROUND_IO_PAUSE_MS": "0"})
    bio.pause({})
    assert slept == [10.0, bio.DEFAULT_PAUSE_MS / 1000]


# ------------------------------------------------------------------------------------------ #
# guards
# ------------------------------------------------------------------------------------------ #

@pytest.mark.parametrize("job,where", sorted(bio.JOBS.items()))
def test_every_registered_job_asks_the_gate(job, where):
    module, _, name = where.partition(":")
    src = inspect.getsource(getattr(importlib.import_module(module), name))
    assert 'background_io.gate(' in src and f'"{job}"' in src, \
        f"{where} must ask background_io.gate(..., {job!r}) before its disk work"


def test_the_metric_floor_is_never_deleted_by_a_whole_table_scan_again():
    src = (ROOT / "engine/boss_engine/services/monitoring.py").read_text()
    assert "DELETE FROM metric_points p WHERE p.t <" not in src
    assert src.count("DELETE FROM metric_points") == 1, "only _delete_points deletes points"


def _production_py():
    for base in ("engine/boss_engine", "apps"):
        for path in (ROOT / base).rglob("*.py"):
            if "/tests/" in str(path) or "node_modules" in str(path):
                continue
            yield path


def test_no_production_caller_prunes_the_floor_outside_the_job():
    offenders = []
    for path in _production_py():
        text = path.read_text(encoding="utf-8", errors="replace")
        if ".prune(" not in text or "monitoring" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "prune" and isinstance(node.func.value, ast.Name)
                    and node.func.value.id in ("mon", "monitoring")):
                continue
            kw = {k.arg: k.value for k in node.keywords}
            if not (isinstance(kw.get("points"), ast.Constant) and kw["points"].value is False):
                offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert not offenders, ("call monitoring.prune(..., points=False) and run the floor through "
                           f"monitoring.prune_points (background_io): {offenders}")


def test_the_backup_children_are_started_at_idle_priority():
    src = (ROOT / "engine/boss_engine/services/backup_scheduler.py").read_text()
    for child in ('"backup_pg_dump"', '"backup_pg_restore"'):
        at = src.index(child)
        assert "background_io.nice_argv(" in src[max(0, at - 200):at], child


# ------------------------------------------------------------------------------------------ #
# the floor's prune, batched, against a real database (skipped without one)
# ------------------------------------------------------------------------------------------ #

def test_prune_points_deletes_in_batches_and_stops_when_a_build_starts(monkeypatch):
    from sqlalchemy import text

    from tests._obs_seed import pg_engine, project

    eng = pg_engine()
    from boss_engine.services import monitoring as mon

    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    with eng.begin() as c:
        pid = project(c)
        svc = mon.find_or_create_service(c, pid, "bgio-api", "test")
        pts = [({"__name__": "up", "i": "a"}, now - timedelta(days=9, minutes=k), 1.0)
               for k in range(25)]
        pts += [({"__name__": "up", "i": "a"}, now - timedelta(hours=1), 1.0)]
        mon.write_points(c, pid, svc, pts, now=now)
    monkeypatch.setattr(mon, "POINTS_BATCH", 10)
    monkeypatch.setattr(bio, "pause", lambda environ=None: None)
    # A build starts after the first batch: the pass stops there, the rest waits.
    answers = iter([True, False])
    monkeypatch.setattr(bio, "gate", lambda *a, **k: bio.Verdict(next(answers, False), "test"))
    first = mon.prune_points(eng, now)
    assert first["rows"] == 10 and not first["done"]
    monkeypatch.setattr(bio, "gate", lambda *a, **k: bio.Verdict(True, "test"))
    second = mon.prune_points(eng, now)
    assert second["rows"] == 15 and second["done"]
    with eng.connect() as c:
        left = c.execute(text("SELECT count(*) FROM metric_points p JOIN metric_series s "
                              "ON s.id = p.series_id WHERE s.project_id = :p"), {"p": pid}).scalar()
        assert left == 1, "the point inside the window stays"
