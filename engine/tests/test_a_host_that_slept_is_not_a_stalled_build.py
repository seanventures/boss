"""A HOST THAT SLEPT IS NOT A STALLED BUILD (video 2 practice run 2, 2026-12-02): the laptop's lid
closed for 15 minutes mid-build, the lease lapsed, a second slot leased the job and the API joined
the live execution. BOSS records the freeze on the executing builds' timelines, and a joined
redelivery says the lease ran out while the host slept — never a silent stall."""
import inspect

from boss_engine.services import code_task_service, host_suspend, run_liveness


def setup_function():
    host_suspend._reset_for_tests()


def test_a_clock_jump_far_past_the_tick_is_a_freeze():
    assert host_suspend.observe(1000.0) is None
    assert host_suspend.observe(1005.0) is None             # one ordinary tick
    found = host_suspend.observe(1005.0 + 15 * 60)            # 15 minutes asleep
    assert found and found["seconds"] >= 14 * 60
    assert host_suspend.suspended_between(1000.0, 1005.0 + 15 * 60) == found["seconds"]
    assert "asleep for 15 min" in host_suspend.words(found)


def test_scheduling_noise_is_not_a_freeze():
    host_suspend.observe(2000.0)
    assert host_suspend.observe(2000.0 + 5 + 30) is None      # 30 s late: noise
    assert host_suspend.last_suspension(3600, now=2100.0) is None


def test_the_freeze_goes_on_every_build_executing_here(monkeypatch):
    seen = []

    class Conn:
        def execute(self, stmt, params):
            class R:
                @staticmethod
                def scalar():
                    return "proj"
            return R()

    class Eng:
        def begin(self):
            import contextlib

            return contextlib.nullcontext(Conn())

    from boss_engine.services import core
    monkeypatch.setattr(core, "emit_event", lambda c, p, kind, actor, et, eid, data:
                        seen.append((kind, eid, data)))
    found = {"start": 0.0, "end": 900.0, "seconds": 895}
    n = host_suspend.record_on_executing_runs(Eng(), found, executing=lambda: ["crun_a"])
    assert n == 1 and seen[0][0] == "code_task.host_suspended" and seen[0][1] == "crun_a"
    assert "asleep" in seen[0][2]["said"]


def test_run_liveness_lists_what_it_executes_and_the_join_reads_the_watch():
    import threading

    gate = threading.Event()
    t = threading.Thread(target=lambda: run_liveness.run_once(_no_row(), "crun_x", gate.wait))
    t.start()
    try:
        for _ in range(100):
            if "crun_x" in run_liveness.executing_ids():
                break
            threading.Event().wait(0.01)
        assert "crun_x" in run_liveness.executing_ids()
    finally:
        gate.set()
        t.join()
    src = inspect.getsource(code_task_service.run_code_task)
    assert "host_suspend.last_suspension(" in src


def test_the_api_starts_the_watch():
    from boss_engine.services import system_threads

    assert "host_suspend.start(engine)" in inspect.getsource(system_threads)


def _no_row():
    """An engine with no row for the run: the claim is this process's (run_liveness._claim)."""
    import contextlib

    class _R:
        def first(self):
            return None

    class _Conn:
        def execute(self, *_a, **_k):
            return _R()

    class _Eng:
        def begin(self):
            return contextlib.nullcontext(_Conn())

    return _Eng()
