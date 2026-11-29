"""THE WORKFLOW ENGINE'S LATENCY BUDGET (BOSSAPP-1511): how long the engine itself takes between
the steps of a run, measured on a real database with no model and no outside work.

A synthetic product workflow set, every step a no-op (`cost_check` with a recording tool), run
end to end by whatever drives runs on this checkout:

  * sequential  — 10 no-op steps in a row
  * fan-out     — one step, a `parallel` of 16 no-op branches, a `join`, one step after it
  * decision    — a step, an Approval gate decided programmatically once it waits, a step
  * timer       — a step, a 1 s `timer`, a step
  * subworkflow — a step, a "Run another workflow" step (a one-step child run), a step
  * hook        — a step, a `hook` step resumed by a signed delivery once it waits, a step

Boundaries recorded, each as p50 / p95 / p99 in milliseconds over every sample of every round:

  run_start       run created                    → its first step started
  step_boundary   a step completed               → the step after it started
  decision_resume the gate's decision approved   → the step after the gate started
  timer_late      the timer was due              → the step after it started
  child_resume    the child run's last step done → the parent's next step started
  hook_resume     the hook's delivery received   → the step after the hook started
  fanout_first    the step before the fan-out done → the first of 16 branches started
  fanout_last     the step before the fan-out done → the last of 16 branches started

MODES. `event` (the default when `workflow_advancer` exists): the engine's own advancer runs the
runs, woken by Postgres NOTIFY — what an install runs. `tick` (BOSS_LATENCY_MODE=tick): the
worker's legacy cadence, `tick_per_step` every BOSS_LATENCY_TICK_SECONDS (20, as
DELIVERY_WORKFLOW_INTERVAL_SECONDS was) — the BEFORE numbers in the PR came from this mode on
unchanged code. scripts/latency-budget.sh runs this file and fails the release on a regression
past BOSS_LATENCY_THRESHOLDS (JSON {"boundary.pXX": ms}); the table is printed and, with
BOSS_LATENCY_REPORT=<path>, written as JSON for the release notes.
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from typing import Any, Optional

import pytest
from sqlalchemy import text

from boss_engine.services import workflow_capability_runner as runner

from .test_workflow_capability_runner import (  # noqa: F401 - fixtures used by name
    Ctx,
    RecordingRegistry,
    _publish,
    _start,
    eng,
    project,
)

try:  # the event-driven advancer (BOSSAPP-1508); absent on a checkout from before it
    from boss_engine.services import workflow_advancer
except ImportError:  # pragma: no cover - the BEFORE measurement
    workflow_advancer = None  # type: ignore[assignment]
try:  # run hooks (BOSSAPP-1516); absent on a checkout from before them
    from boss_engine.services import run_hooks
except ImportError:  # pragma: no cover - the BEFORE measurement
    run_hooks = None  # type: ignore[assignment]

MODE = os.environ.get("BOSS_LATENCY_MODE") or ("event" if workflow_advancer else "tick")
ROUNDS = int(os.environ.get("BOSS_LATENCY_ROUNDS") or (5 if MODE == "event" else 1))
TICK_SECONDS = float(os.environ.get("BOSS_LATENCY_TICK_SECONDS") or 20)
#: The targets of epic BOSSAPP-1507. scripts/latency-budget.sh passes its own (the same, unless a
#: release relaxes one on purpose, in writing).
DEFAULT_THRESHOLDS = {
    "step_boundary.p50": 250, "step_boundary.p99": 1000,
    "decision_resume.p50": 500, "decision_resume.p99": 1000,
    "run_start.p50": 500,
    "timer_late.p50": 500,
    "child_resume.p50": 500,
    "hook_resume.p50": 500,
    "fanout_last.p50": 2000,
}
BOUNDARIES = ("run_start", "step_boundary", "decision_resume", "timer_late", "child_resume",
              "hook_resume", "fanout_first", "fanout_last")


class NoOpCosts:
    """`cost_check`'s tool: answers at once, records nothing but that it was asked."""

    def __init__(self) -> None:
        self.name, self.kind, self.description, self.parameters = "get_costs", "read", "x", {}
        self.calls = 0
        self._lock = threading.Lock()

    def handler(self, ctx, *, project_id, actor, args):
        with self._lock:
            self.calls += 1
        return {"spend_usd": 0}


def _noop(step_id: str, nxt: list[str]) -> dict[str, Any]:
    return {"id": step_id, "kind": "capability", "binding": {"capability": "cost_check"},
            "next": nxt}


def _chain(prefix: str, n: int, tail: Optional[str] = None) -> list[dict[str, Any]]:
    ids = [f"{prefix}{i}" for i in range(1, n + 1)]
    return [_noop(sid, [ids[i + 1]] if i + 1 < n else ([tail] if tail else []))
            for i, sid in enumerate(ids)]


def _shapes(c, project_id: str) -> dict[str, dict[str, Any]]:
    """The five workflows, published once; returns {name: {version_id, ...}}."""
    _, child = _publish(c, project_id, "lat_child", [_noop("c1", [])], "c1")
    branches = [f"b{i}" for i in range(1, 17)]
    specs = {
        "sequential": (_chain("s", 10), "s1"),
        "fanout": ([_noop("pre", ["fan"]),
                    {"id": "fan", "kind": "parallel", "branches": branches, "join": "j"},
                    *[_noop(b, ["j"]) for b in branches],
                    {"id": "j", "kind": "join", "wait_for": branches, "next": ["post"]},
                    _noop("post", [])], "pre"),
        "decision": ([_noop("a", ["gate"]),
                      {"id": "gate", "kind": "decision", "question": "Go on?", "next": ["b"]},
                      _noop("b", [])], "a"),
        "timer": ([_noop("a", ["t"]),
                   {"id": "t", "kind": "timer", "wait_seconds": 1, "next": ["b"]},
                   _noop("b", [])], "a"),
        "subworkflow": ([_noop("a", ["sub"]),
                         {"id": "sub", "kind": "subworkflow",
                          "binding": {"workflow_version_id": child["id"]}, "next": ["b"]},
                         _noop("b", [])], "a"),
    }
    if run_hooks is not None:
        specs["hook"] = ([_noop("a", ["h"]),
                          {"id": "h", "kind": "hook", "caller": {"policy": "hmac"},
                           "next": ["b"]},
                          _noop("b", [])], "a")
    out = {}
    for name, (steps, entry) in specs.items():
        _, version = _publish(c, project_id, f"lat_{name}", steps, entry)
        out[name] = {"version_id": version["id"]}
    return out


class TickDriver:
    """The worker as it was: the run-capabilities tick every TICK_SECONDS, on its own thread."""

    def __init__(self, engine, project_id: str) -> None:
        self.engine, self.project_id = engine, project_id
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="latency-tick")

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                runner.tick_per_step(self.engine, Ctx(self.engine), project_id=self.project_id)
            except Exception:  # noqa: BLE001 - the next tick tries again, as the worker's does
                pass
            self._stop.wait(TICK_SECONDS)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=60)


class EventDriver:
    """The engine's own advancer, as the API runs it, in this process."""

    def __init__(self, engine, project_id: str) -> None:
        self.advancer = workflow_advancer.Advancer(engine, ctx_factory=lambda: Ctx(engine),
                                                  worker_id="latency-budget")

    def start(self) -> None:
        self.advancer.start()

    def stop(self) -> None:
        self.advancer.stop()


def _pct(values: list[float], q: float) -> Optional[float]:
    """percentile_cont: linear between the two nearest ranks."""
    if not values:
        return None
    ordered = sorted(values)
    pos = (len(ordered) - 1) * q
    lo, hi = int(pos), min(int(pos) + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def _ms(later: Optional[datetime], earlier: Optional[datetime]) -> Optional[float]:
    if later is None or earlier is None:
        return None
    return (later - earlier).total_seconds() * 1000.0


def _rows(c, run_id: str) -> dict[str, dict[str, Any]]:
    return {r["step_id"]: dict(r) for r in c.execute(text(
        "SELECT step_id, step_kind, status, started_at, completed_at, run_after, decision_id, "
        "child_workflow_run_id FROM workflow_step_runs WHERE workflow_run_id = :r"),
        {"r": run_id}).mappings().all()}


def _measure(c, runs: dict[str, str], decided: dict[str, datetime],
             samples: dict[str, list[float]]) -> None:
    def add(name: str, value: Optional[float]) -> None:
        if value is not None:
            samples[name].append(value)

    for name, run_id in runs.items():
        steps = _rows(c, run_id)
        created = c.execute(text("SELECT created_at FROM workflow_runs WHERE id = :r"),
                            {"r": run_id}).scalar()
        first = {"sequential": "s1", "fanout": "pre"}.get(name, "a")
        add("run_start", _ms(steps[first]["started_at"], created))
        if name == "sequential":
            for i in range(1, 10):
                add("step_boundary", _ms(steps[f"s{i + 1}"]["started_at"],
                                         steps[f"s{i}"]["completed_at"]))
        elif name == "fanout":
            done = steps["pre"]["completed_at"]
            starts = [steps[f"b{i}"]["started_at"] for i in range(1, 17)]
            add("fanout_first", _ms(min(starts), done))
            add("fanout_last", _ms(max(starts), done))
            add("step_boundary", _ms(steps["post"]["started_at"],
                                     max(steps[f"b{i}"]["completed_at"] for i in range(1, 17))))
        elif name == "decision":
            add("decision_resume", _ms(steps["b"]["started_at"], decided.get(run_id)))
        elif name == "timer":
            add("timer_late", _ms(steps["b"]["started_at"], steps["t"]["run_after"]))
        elif name == "subworkflow":
            child = steps["sub"]["child_workflow_run_id"]
            child_done = c.execute(text(
                "SELECT max(completed_at) FROM workflow_step_runs WHERE workflow_run_id = :r"),
                {"r": child}).scalar()
            add("child_resume", _ms(steps["b"]["started_at"], child_done))
        elif name == "hook":
            received = c.execute(text(
                "SELECT received_at FROM run_hooks WHERE step_run_id = "
                "(SELECT id FROM workflow_step_runs WHERE workflow_run_id = :r AND step_id = 'h')"),
                {"r": run_id}).scalar()
            add("hook_resume", _ms(steps["b"]["started_at"], received))


def _settled(c, run_ids: list[str]) -> bool:
    open_runs = c.execute(text(
        "SELECT count(*) FROM workflow_runs WHERE id = ANY(:ids) "
        "AND status NOT IN ('completed','failed','cancelled','deadlettered','blocked')"),
        {"ids": run_ids}).scalar()
    return int(open_runs or 0) == 0


def _approve_waiting_gates(c, run_ids: list[str], decided: dict[str, datetime]) -> None:
    """A person answering: every gate that waits is approved, and when is recorded."""
    rows = c.execute(text(
        "SELECT s.workflow_run_id, s.decision_id FROM workflow_step_runs s "
        "JOIN decisions d ON d.id = s.decision_id "
        "WHERE s.workflow_run_id = ANY(:ids) AND s.status = 'waiting' AND d.status = 'pending'"),
        {"ids": run_ids}).mappings().all()
    for row in rows:
        at = c.execute(text(
            "UPDATE decisions SET status = 'approved', approved_by = 'latency-budget', "
            "approved_at = clock_timestamp(), updated_at = now() WHERE id = :d "
            "RETURNING approved_at"), {"d": row["decision_id"]}).scalar()
        decided[str(row["workflow_run_id"])] = at


def _deliver_waiting_hooks(c, run_ids: list[str]) -> None:
    """A sender answering: every open signed hook of these runs gets a signed delivery to the URL
    its step shows, through the public door's own verifier (run_hooks.receive_signed)."""
    if run_hooks is None:
        return
    rows = c.execute(text(
        "SELECT h.project_id, h.secret_ref_id, s.output->'hook'->>'path' AS path "
        "FROM run_hooks h JOIN workflow_step_runs s ON s.id = h.step_run_id "
        "WHERE h.run_id = ANY(:ids) AND h.status = 'open' AND s.status = 'waiting' "
        "AND h.purpose = 'hook'"), {"ids": run_ids}).mappings().all()
    for row in rows:
        # The budget plays the sender, who was handed the secret when the hook was made.
        secret = run_hooks._read_secret(c, row["project_id"], row["secret_ref_id"])  # noqa: SLF001
        body = b'{"ok": true}'
        ts = int(time.time())
        token = row["path"].rsplit("/", 1)[-1]
        result = run_hooks.receive_signed(c, token, body, {
            "x-boss-timestamp": str(ts),
            "x-boss-signature": run_hooks.sign(secret, ts, token, body)})
        assert result["status"] == "received", result


def _table(stats: dict[str, dict[str, Any]]) -> str:
    lines = [f"workflow latency budget (mode={MODE}, rounds={ROUNDS})",
             f"{'boundary':<16} {'n':>4} {'p50 ms':>10} {'p95 ms':>10} {'p99 ms':>10}"]
    for name in BOUNDARIES:
        s = stats[name]
        cells = [f"{s[k]:>10.0f}" if s[k] is not None else f"{'-':>10}"
                 for k in ("p50", "p95", "p99")]
        lines.append(f"{name:<16} {s['n']:>4} {' '.join(cells)}")
    return "\n".join(lines)


def _thresholds() -> dict[str, float]:
    raw = os.environ.get("BOSS_LATENCY_THRESHOLDS")
    return {**DEFAULT_THRESHOLDS, **(json.loads(raw) if raw else {})}


def test_the_engine_moves_a_run_within_its_latency_budget(eng, project, monkeypatch):  # noqa: F811
    if MODE == "event" and workflow_advancer is None:
        pytest.skip("event mode needs workflow_advancer")
    tool = NoOpCosts()
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([tool]))
    with eng.begin() as c:
        shapes = _shapes(c, project)

    driver = (EventDriver if MODE == "event" else TickDriver)(eng, project)
    samples: dict[str, list[float]] = {name: [] for name in BOUNDARIES}
    driver.start()
    try:
        for _round in range(ROUNDS):
            runs: dict[str, str] = {}
            decided: dict[str, datetime] = {}
            with eng.begin() as c:
                for name, shape in shapes.items():
                    runs[name] = _start(c, project, shape["version_id"], {})["id"]
            deadline = time.monotonic() + (60 if MODE == "event" else 1800)
            while time.monotonic() < deadline:
                with eng.begin() as c:
                    _approve_waiting_gates(c, list(runs.values()), decided)
                    _deliver_waiting_hooks(c, list(runs.values()))
                    if _settled(c, list(runs.values())):
                        break
                time.sleep(0.02)
            with eng.connect() as c:
                statuses = {name: c.execute(text("SELECT status FROM workflow_runs WHERE id=:r"),
                                            {"r": run_id}).scalar()
                            for name, run_id in runs.items()}
                assert set(statuses.values()) == {"completed"}, statuses
                _measure(c, runs, decided, samples)
    finally:
        driver.stop()
        if run_hooks is not None:
            # The signed hooks' secrets are project secrets; the project fixture's teardown
            # deletes the project, which a secret reference would hold on to.
            with eng.begin() as c:
                c.execute(text("DELETE FROM secret_versions WHERE secret_ref_id IN "
                               "(SELECT id FROM secret_refs WHERE project_id = :p)"),
                          {"p": project})
                c.execute(text("DELETE FROM secret_refs WHERE project_id = :p"), {"p": project})

    stats = {name: {"n": len(v), "p50": _pct(v, 0.5), "p95": _pct(v, 0.95), "p99": _pct(v, 0.99)}
             for name, v in samples.items()}
    print("\n" + _table(stats))
    report = os.environ.get("BOSS_LATENCY_REPORT")
    if report:
        with open(report, "w", encoding="utf-8") as handle:
            json.dump({"mode": MODE, "rounds": ROUNDS, "stats": stats}, handle, indent=2)
    assert tool.calls >= ROUNDS * (10 + 18 + 2 + 2 + 3 + (2 if run_hooks else 0)), tool.calls
    if MODE != "event" and os.environ.get("BOSS_LATENCY_ENFORCE") != "1":
        return   # the legacy cadence is measured, not judged
    over = []
    for key, limit in _thresholds().items():
        name, q = key.rsplit(".", 1)
        got = stats.get(name, {}).get(q)
        if got is not None and got > float(limit):
            over.append(f"{key} {got:.0f} ms > {float(limit):.0f} ms")
    assert not over, "latency budget exceeded: " + "; ".join(over) + "\n" + _table(stats)
