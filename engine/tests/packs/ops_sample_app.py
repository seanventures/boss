"""The sample Case Management pack app, for the Phase 5 exit test (docs/packs/OPS.md).

A fixture, not a mock of the loop: the app's metrics come from RUNNING its handler code. Each
release's source (``ops_fixture/sample_app/app/handlers.py`` is the known-good one,
``ops_fixture/faults/*.py`` are bad ones) is executed against a synthetic case store, and the
per-request query counts and ingest counts it produces become the series Vigil reads:

    p95 latency   base + per-query cost, over a fixed sample of cases (a few are large)
    error ratio   requests slower than the timeout fail
    alert inflow  alerts ingested per file; upstream files overlap, so a release that dedupes
                  only within a file multiplies inflow

So injecting a fault is deploying a bad release (it lands in the change feed), and fixing it is
a governed build writing new handler source that the app's own checks
(``ops_fixture/sample_app/checks``) gate before a person merges and it deploys.

Everything is deterministic: the same clock gives the same series. Synthetic data only.
"""
from __future__ import annotations

import hashlib
import math
import shutil
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

import numpy as np

from boss_engine.vigil.series import SeriesKey, SignalMeta, make_series

FIXTURE = Path(__file__).resolve().parent / "ops_fixture"
GOOD = FIXTURE / "sample_app" / "app" / "handlers.py"
CHECKS = FIXTURE / "sample_app" / "checks" / "checks_handlers.py"
STEP = 300
DAY = 86400
#: Monday 2026-11-30 00:00 UTC (the same calendar anchor Vigil's synthetic tests use).
EPOCH = 1_795_996_800
BASE_LATENCY_S = 0.10
PER_QUERY_S = 0.02
TIMEOUT_S = 1.2
FILE_ALERTS = 100
FILE_OVERLAP = 3


def fault_source(name: str) -> str:
    return (FIXTURE / "faults" / f"{name}.py").read_text()


class FakeDB:
    """50 normal cases (3-14 notes) and 5 large ones (60 notes); every query is counted."""

    def __init__(self) -> None:
        self.note_ids = {i: list(range(i * 100, i * 100 + 3 + (i * 7) % 12)) for i in range(1, 51)}
        self.note_ids.update({i: list(range(i * 100, i * 100 + 60)) for i in range(51, 56)})
        self.queries = 0

    def query(self, what: str, key: int) -> Any:
        self.queries += 1
        if what == "case":
            return {"id": key, "title": f"Sample case {key}"}
        if what == "note_ids":
            return list(self.note_ids[key])
        if what == "note":
            return {"id": key, "body": "synthetic note"}
        if what == "notes_for_case":
            return [{"id": n, "body": "synthetic note"} for n in self.note_ids[key]]
        raise KeyError(what)


@dataclass
class Store:
    seen: set = field(default_factory=set)
    alerts: list = field(default_factory=list)


def load(source: str) -> types.ModuleType:
    mod = types.ModuleType("sample_case_handlers")
    exec(compile(source, "handlers.py", "exec"), mod.__dict__)  # noqa: S102 - fixture source
    return mod


def profile(source: str) -> dict[str, float]:
    """What a release's code does, measured by running it."""
    h = load(source)
    latencies = []
    for case_id in range(1, 56):
        db = FakeDB()
        h.read_case(db, case_id)
        latencies.append(BASE_LATENCY_S + PER_QUERY_S * db.queries)
    lat = np.array(latencies)
    store, ingested = Store(), []
    for k in range(FILE_OVERLAP, FILE_OVERLAP + 6):   # overlapping upstream files
        rows = [{"alert_id": a} for a in range((k - FILE_OVERLAP + 1) * FILE_ALERTS - FILE_ALERTS
                                               * (FILE_OVERLAP - 1), (k - FILE_OVERLAP + 2)
                                               * FILE_ALERTS)]
        ingested.append(len(h.ingest(rows, store)))
    steady = float(np.mean(ingested[FILE_OVERLAP:]))
    return {"p95": float(np.percentile(lat, 95)),
            "error_ratio": float(np.mean(lat > TIMEOUT_S)),
            "inflow_factor": steady / FILE_ALERTS}


def run_checks(source: str) -> list[dict[str, Any]]:
    """The app's own checks on a candidate release: what the build's test gate runs."""
    checks = load(CHECKS.read_text())
    h = load(source)
    out = []
    for name in sorted(n for n in vars(checks) if n.startswith("check_")):
        fn = getattr(checks, name)
        try:
            fn(h, Store() if "ingest" in name else FakeDB())
            out.append({"check": name, "ok": True})
        except AssertionError as e:
            out.append({"check": name, "ok": False, "why": str(e)[:200]})
    return out


def _noise(metric: str, t: np.ndarray) -> np.ndarray:
    """Deterministic noise in [-1, 1] per (metric, bucket)."""
    seed = int(hashlib.sha256(metric.encode()).hexdigest()[:8], 16)
    x = np.sin((t // STEP).astype(np.float64) * 12.9898 + seed) * 43758.5453
    return (x - np.floor(x)) * 2 - 1


def _season(t: np.ndarray) -> np.ndarray:
    h = (t % DAY) / 3600.0
    day = ((t - EPOCH) // DAY) % 7
    weekend = np.where(day >= 5, 0.7, 1.0)
    return (1.0 + 0.5 * np.sin((h - 9) / 24 * 2 * np.pi)) * weekend


class SampleCaseApp:
    """The deployed app: a release history, a workspace, a clock and its metrics."""

    def __init__(self, workspace: Path, *, now: int, since_days: int = 60) -> None:
        self.workspace = workspace
        shutil.copytree(FIXTURE / "sample_app", workspace, dirs_exist_ok=True)
        self.now = now
        self.releases: list[dict[str, Any]] = []
        self._profiles: dict[str, dict[str, float]] = {}
        self.deploy(GOOD.read_text(), at=now - since_days * DAY, title="release r1: initial")
        self.due_soon = 5.0
        self.cleared_per_hour = 10.0

    # the world ---------------------------------------------------------------------------
    def clock(self) -> int:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += int(seconds)

    def deploy(self, source: str, *, at: int, title: str) -> dict[str, Any]:
        version = f"r{len(self.releases) + 1}"
        digest = hashlib.sha256(source.encode()).hexdigest()
        if digest not in self._profiles:
            self._profiles[digest] = profile(source)
        self.releases.append({"version": version, "at": int(at), "title": title,
                              "sha256": digest})
        (self.workspace / "app" / "handlers.py").write_text(source)
        return self.releases[-1]

    def inject_fault(self, name: str, title: str) -> dict[str, Any]:
        """Deploy a bad release now (it is a change BOSS sees in the feed)."""
        return self.deploy(fault_source(name), at=self.now, title=title)

    def changes(self, start: int, end: int) -> list[dict[str, Any]]:
        return [{"kind": "deploy", "at": r["at"], "title": r["title"], "ref": r["version"],
                 "source": "boss"} for r in self.releases if start <= r["at"] <= end]

    # metrics -----------------------------------------------------------------------------
    def _release_profiles(self, t: np.ndarray) -> list[dict[str, float]]:
        ats = np.array([r["at"] for r in self.releases])
        idx = np.searchsorted(ats, t, side="right") - 1
        return [self._profiles[self.releases[max(i, 0)]["sha256"]] for i in idx]

    def values(self, name: str, t: np.ndarray) -> np.ndarray:
        prof = self._release_profiles(t)
        n = _noise(name, t)
        if name == "http_request_duration_p95_seconds":
            return np.array([p["p95"] for p in prof]) * (1 + 0.03 * n)
        if name == "http_error_ratio":
            return np.array([p["error_ratio"] for p in prof]) + 0.001 * np.abs(n)
        if name == "http_requests_total":
            return 40.0 * _season(t) * (1 + 0.05 * n)
        if name == "case_mgmt_alerts_ingested_total":
            return 30.0 * _season(t) * np.array([p["inflow_factor"] for p in prof]) \
                * (1 + 0.04 * n)
        if name == "case_mgmt_ingest_files_total":
            return np.ones(len(t))
        if name == "case_mgmt_alerts_due_soon":
            return np.full(len(t), self.due_soon)
        if name == "case_mgmt_alerts_cleared_per_hour":
            return np.full(len(t), self.cleared_per_hour)
        if name == "case_mgmt_unrouted_alerts":
            return np.zeros(len(t))
        if name == "db_connections_in_use_ratio":
            return 0.3 + 0.02 * n
        return np.full(len(t), np.nan)

    def metrics(self, metric: Mapping[str, Any], start: int, end: int) -> Any:
        """A Series on the 5-minute grid; buckets after `now` do not exist yet."""
        end = min(int(end), self.now)
        first = int(math.ceil(start / STEP) * STEP)
        t = np.arange(first, end, STEP, dtype=np.int64)
        meta = SignalMeta(kind=metric.get("signal") or "other",
                          direction=metric.get("direction") or "both", unit=metric.get("unit"))
        return make_series(SeriesKey(metric["name"], service=metric.get("component")), meta,
                           STEP, t, self.values(metric["name"], t))


class ScriptedGovernedBuild:
    """The governed build, played as the scripted conformance engine plays a build: the
    implement stage writes the fixture's source (attempt by attempt), BOSS's test gate runs the
    app's own checks, the review gate needs the brief's acceptance criteria, a pull request opens
    and WAITS FOR A PERSON to merge it, and the deploy ships the merged release."""

    def __init__(self, app: SampleCaseApp, attempts: Sequence[str] = ()) -> None:
        self.app = app
        self.attempts = list(attempts) or [GOOD.read_text()]
        self.tasks: dict[str, dict[str, Any]] = {}
        self.deploys: list[str] = []
        #: a deploy policy that asks a person (off by default)
        self.deploy_gate = False
        self.deploy_gate_asked: list[str] = []
        self.deploy_gate_approved: set[str] = set()

    def request_build(self, brief: dict[str, Any]) -> dict[str, Any]:
        if not brief.get("acceptance_criteria") or "Cause:" not in brief.get("instructions", ""):
            return {"ref": "", "error": "a code task needs its cause and acceptance criteria"}
        ref = f"crun_sfix{len(self.tasks) + 1:04d}"
        self.tasks[ref] = {"brief": brief, "state": "building", "gates": [], "merged": False}
        return {"ref": ref}

    def build_state(self, ref: str) -> dict[str, Any]:
        task = self.tasks[ref]
        if task["state"] == "building":
            n = len([t for t in self.tasks.values() if t.get("source")])
            task["source"] = self.attempts[min(n, len(self.attempts) - 1)]
            checks = run_checks(task["source"])
            task["gates"] = [{"gate": "tests", "ok": all(c["ok"] for c in checks),
                              "checks": checks},
                             {"gate": "review", "ok": bool(task["brief"]["acceptance_criteria"])},
                             {"gate": "quality", "ok": True}]
            task["state"] = "pr_open" if all(g["ok"] for g in task["gates"]) else "failed"
            task["pr_url"] = f"https://git.example/sample/case-app/pull/{len(self.tasks)}"
        elif task["state"] == "pr_open" and task["merged"]:
            task["state"] = "merged"
        return {"state": task["state"], "pr_url": task.get("pr_url", "")}

    def merge(self, ref: str) -> None:
        """A person merges the pull request (the normal gate the loop waits on)."""
        assert self.tasks[ref]["state"] == "pr_open", self.tasks[ref]["state"]
        self.tasks[ref]["merged"] = True

    def deploy(self, ref: str, previous: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        task = self.tasks[ref]
        if task["state"] != "merged":
            return {"state": "waiting"}
        if previous is None and self.deploy_gate:
            # The environment's deploy policy asks a person first (deploy_app plans the run).
            self.deploy_gate_asked.append(ref)
            return {"state": "waiting", "deployment_id": f"dep_plan_{ref}"}
        if self.deploy_gate and ref not in self.deploy_gate_approved:
            return {"state": "waiting", "deployment_id": f"dep_plan_{ref}"}
        rel = self.app.deploy(task["source"], at=self.app.now,
                              title=f"release: {task['brief']['title']}")
        self.deploys.append(ref)
        return {"state": "deployed", "deployment_id": f"dep_{rel['version']}",
                "at": self.app.now}


def ports_for(app: SampleCaseApp, build: ScriptedGovernedBuild, *,
              investigate: Callable[[str, dict], dict],
              notified: Optional[list] = None) -> Any:
    from boss_engine.vigil.companion import Ports

    return Ports(metrics=app.metrics, changes=app.changes, investigate=investigate,
                 request_build=build.request_build, build_state=build.build_state,
                 deploy=build.deploy, now=app.clock,
                 notify=lambda who, inc: (notified if notified is not None else []).append(
                     (list(who), inc["id"], inc["stage"])))
